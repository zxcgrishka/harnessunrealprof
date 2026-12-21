#!/usr/bin/env python3
"""Evaluate actual user prompts against independently authored Unreal checks."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unreal_harness.diagnostics.evaluation import load_suite, render, score, quality_metrics
from unreal_harness.hooks import Hooks
from unreal_harness.execution.transport import FileExecutionTransport, commandlet_session, validate_response
from unreal_harness.verification.acceptance import evaluate_criteria
from unreal_harness.diagnostics.health import inspect_project
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.session.agent import TaskAgent
from unreal_harness.unreal.guidance import GUIDE_VERSION
from unreal_harness.unreal.contracts.action_contract import expand_document_recipes, is_mutating
from scripts.create_smoke_project import create_project
from scripts.run_ue_smoke_test import resolve_editor


def case_metrics(result, events):
    result = result or {}
    metrics = result.get('model_metrics', {})
    return {'model_requests': metrics.get('requests', 0), 'format_fallbacks': metrics.get('fallbacks', 0),
            'correction_retries': sum(e.get('kind') == 'model_validation_error' and e.get('will_retry') is True for e in events),
            'model_errors': sum(e.get('kind') == 'model_error' for e in events),
            'recovery_attempts': result.get('recovery_attempts', 0),
            'stop_reason': result.get('error') or result.get('phase', 'evaluation_error')}


@contextmanager
def evaluation_project(args):
    """Own only the Editor started for a newly created test project."""
    if not args.disposable:
        yield Path(args.project).expanduser().resolve()
        return
    if not args.graph_plugin_package:
        raise ValueError('--disposable requires --graph-plugin-package for project preflight')
    editor_cmd = resolve_editor(args.editor_cmd)
    editor = editor_cmd.with_name('UnrealEditor.exe' if os.name == 'nt' else 'UnrealEditor')
    if not editor.is_file():
        raise ValueError('UnrealEditor executable not found: ' + str(editor))
    project = create_project(args.disposable, graph_plugin_package=args.graph_plugin_package.expanduser().resolve())
    play_world = None
    if getattr(args, 'play_fixture_project', None):
        source = args.play_fixture_project.expanduser().resolve() / 'Content/CodexHarnessSmoke'
        if not (source / 'PlayFixture.umap').is_file():
            raise ValueError('Play fixture project must contain Content/CodexHarnessSmoke/PlayFixture.umap')
        shutil.copytree(source, project.parent / 'Content/CodexHarnessSmoke')
        play_world = '/Game/CodexHarnessSmoke/PlayFixture'
    options = {}
    if os.name == 'nt':
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
        options['startupinfo'] = startup
    log = (project.parent / 'editor-eval.log').open('w', encoding='utf-8')
    process = None
    try:
        process = subprocess.Popen([str(editor), str(project), *([play_world] if play_world else []), '-unattended', '-nop4', '-nosplash', '-NullRHI', '-stdout'],
                                   cwd=str(project.parent), stdout=log, stderr=subprocess.STDOUT, **options)
        transport = FileExecutionTransport(project.parent, timeout=120)
        transport.submit({'commands': [{'id': 'ready', 'action': 'system.capabilities', 'arguments': {}}]})
        yield project
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=30)
        log.close()


def reopen_case(project, editor_cmd, case):
    """Read saved assets in a fresh Unreal process, with independent golden checks."""
    runtime = project.parent / 'Content/Python'
    document = {'run_id': uuid.uuid4().hex, 'commands': []}
    for index, criterion in enumerate(case['criteria']):
        command = dict(criterion['command'], id='reopen_' + str(index))
        document['commands'].append(command)
    with commandlet_session(project.parent):
        (runtime / 'actions.json').write_text(json.dumps(document, ensure_ascii=False), encoding='utf-8')
        (runtime / 'result.json').unlink(missing_ok=True)
        completed = subprocess.run([str(editor_cmd), str(project), '-run=pythonscript',
                                    '-script=' + (runtime / 'execute_actions.py').as_posix(),
                                    '-unattended', '-nop4', '-nosplash', '-NullRHI'],
                                   cwd=str(project.parent), stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=180)
        if completed.returncode:
            raise RuntimeError('Reopen commandlet failed with exit code ' + str(completed.returncode))
        result = json.loads((runtime / 'result.json').read_text(encoding='utf-8-sig'))
        validate_response(result, document)
    criteria = [dict(criterion, command=command) for criterion, command in zip(case['criteria'], document['commands'])]
    checks = evaluate_criteria(criteria, [result] * len(criteria))
    return {'success': bool(checks) and all(c['success'] for c in checks) and not result.get('changed_objects'),
            'checks': checks, 'result': result}


class EvalTransport(FileExecutionTransport):
    """Explicit known failure injection; the failed batch is never submitted."""
    fault_armed = False
    fault_injected = False
    deny_mutations = False
    mutation_denied = False

    def submit(self, document, **kwargs):
        writes = [c for c in expand_document_recipes(document)[0]['commands'] if is_mutating(c)]
        if self.deny_mutations and writes:
            self.mutation_denied = True
            raise ValueError('Negative evaluation attempted a mutation; batch was not sent to Unreal')
        if self.fault_armed and writes and not document.get('dry_run'):
            self.fault_armed, self.fault_injected = False, True
            first = writes[0]['id']
            return {'success': False, 'run_id': document.get('run_id'), 'changed_objects': [],
                    'commands': [{'id': c['id'], 'action': c['action'], 'success': c['id'] != first,
                                  'skipped': c['id'] != first, 'data': {},
                                  **({'error': 'Injected known failure; batch was not sent to Editor', 'error_code': 'eval_injected_failure'} if c['id'] == first else {})}
                                 for c in document['commands']]}
        return super().submit(document, **kwargs)


def save_report(output, summary):
    passed = sum(record["success"] for record in summary["cases"])
    summary.update(passed=passed, pass_rate=passed / summary["requested"], quality=quality_metrics(summary["cases"]))
    temporary = output.with_suffix(".tmp")
    temporary.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=ROOT / "evals/agent-tasks.json")
    parser.add_argument("--validate-only", action="store_true")
    parser.add_argument('--goal-plan', action='store_true', help='Exercise planning, stage workers and final acceptance')
    parser.add_argument("--case", action="append", help="Run selected case IDs in the order given; repeat to select more")
    parser.add_argument("--fail-fast", action="store_true", help="Stop after recording the first failing case")
    project_options = parser.add_mutually_exclusive_group()
    project_options.add_argument("--project")
    project_options.add_argument("--disposable", type=Path, help="Create a new test project and own its hidden Editor process")
    parser.add_argument("--graph-plugin-package", type=Path, help="Built UnrealCodexGraph package for --disposable")
    parser.add_argument("--editor-cmd", type=Path)
    parser.add_argument("--play-fixture-project", type=Path, help="Copy the trusted PlayFixture map into a disposable project and open it")
    parser.add_argument("--reopen", action="store_true", help="Verify cases marked reopen in a fresh commandlet after the owned Editor stops")
    parser.add_argument("--model")
    parser.add_argument("--hooks", type=Path, help="Use a trusted hook configuration for this experiment")
    parser.add_argument("--no-skills", action="store_true")
    parser.add_argument("--no-compaction", action="store_true", help="Compare with strict context rejection, keeping the same budget")
    parser.add_argument("--endpoint")
    parser.add_argument("--api-key")
    parser.add_argument('--model-profile', type=json.loads)
    parser.add_argument('--llm-timeout', type=float, default=120)
    parser.add_argument('--quantization-label', help='Unverified user-provided label for report provenance')
    parser.add_argument("--trials", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--max-steps", type=int, choices=range(2, 31), default=8)
    parser.add_argument("--task-timeout", type=float, default=300)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        suite = load_suite(args.suite)
        if args.case:
            cases = {case["id"]: case for case in suite["cases"]}
            unknown = sorted(set(args.case) - cases.keys())
            if unknown:
                raise ValueError("Unknown case IDs: " + ", ".join(unknown))
            if len(set(args.case)) != len(args.case):
                raise ValueError("Duplicate --case IDs; use --trials to repeat cases")
            suite["cases"] = [cases[name] for name in args.case]
        if args.validate_only:
            print("Suite valid: {} prompts and golden checks. Unreal/model execution was not tested.".format(len(suite["cases"])))
            return 0
        if not args.project and not args.disposable:
            raise ValueError("Live evaluation requires --project or --disposable; use --validate-only for offline validation")
        if args.play_fixture_project and not args.disposable:
            raise ValueError("--play-fixture-project requires --disposable")
        if args.reopen and not args.disposable:
            raise ValueError("--reopen requires --disposable so the evaluator owns Editor shutdown")
        with evaluation_project(args) as project:
            args.project = str(project)
            status = run_cases(args, suite)
        if args.reopen:
            summary = json.loads(args.output.read_text(encoding='utf-8'))
            cases = {case['id']: case for case in suite['cases']}
            for record in summary['cases']:
                if record['reopen']['status'] != 'pending':
                    continue
                try:
                    case = render(cases[record['id']], record['namespace'])
                    started = time.monotonic()
                    record['reopen'] = {'status': 'completed', **reopen_case(project, resolve_editor(args.editor_cmd), case),
                                        'elapsed_seconds': time.monotonic() - started}
                    record['success'] = record['reopen']['success']
                except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
                    record['reopen'] = {'status': 'failed', 'success': False, 'error': str(exc)}
                    record['success'] = False
                save_report(args.output, summary)
            status = 0 if summary['passed'] == summary['requested'] else 1
            print("Final success rate: {}/{}; report: {}".format(summary["passed"], summary["requested"], args.output))
        return status
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 2


def run_cases(args, suite):
    project, checks = inspect_project(args.project)
    if any(c["status"] == "fail" for c in checks):
        raise ValueError("Project preflight failed: " + "; ".join(c["message"] for c in checks if c["status"] == "fail"))
    transport = EvalTransport(project, timeout=30)
    planner = OpenAICompatiblePlanner(model=args.model, endpoint=args.endpoint, api_key=args.api_key, profile=args.model_profile, timeout=args.llm_timeout)
    planner.disable_skills = args.no_skills
    planner.disable_compaction = args.no_compaction
    hooks = Hooks.from_file(args.hooks) if args.hooks else None
    agent = TaskAgent(transport, planner, max_steps=args.max_steps, task_timeout=args.task_timeout,
                      max_inspection_rounds=planner.profile.get('max_inspection_rounds', 6), hooks=hooks)
    run_id = "Run_" + uuid.uuid4().hex[:12]
    records = []
    output = args.output or project / "Saved/HarnessEvals" / (run_id + ".json")
    args.output = output
    output.parent.mkdir(parents=True, exist_ok=True)
    requested = len(suite["cases"]) * args.trials
    for trial in range(args.trials):
        for raw_case in suite["cases"]:
            namespace = "/Game/HarnessAgentEvals/{}/Trial_{}/{}".format(run_id, trial, raw_case["id"])
            case = render(raw_case, namespace)
            started = time.monotonic()
            result = None
            trace = []
            planned = args.goal_plan
            if planned:
                def capture(event):
                    # Preserve native receipts but never retain model payloads across stages.
                    keys = ('kind', 'task_id', 'will_retry', 'success', 'compacted')
                    if event.get('kind') in {'unreal_request', 'unreal_response'}:
                        keys += ('document', 'result', 'request_id')
                    trace.append({key: event[key] for key in keys if key in event})
                agent.progress_callback = capture
            try:
                with transport.session():
                    transport.deny_mutations = False
                    transport.mutation_denied = False
                    transport.fault_armed = transport.fault_injected = False
                    if case.get("setup"):
                        preflight = transport.submit(dict(case["setup"], dry_run=True))
                        if not preflight.get("success"):
                            raise RuntimeError("Evaluation setup preflight failed")
                        setup = transport.submit(dict(case["setup"], dry_run=False))
                        if not setup.get("success"):
                            raise RuntimeError("Evaluation setup failed; see " + str(setup.get("audit_path")))
                    transport.fault_armed = bool(case.get('inject_known_failure'))
                    transport.deny_mutations = case.get('expected') == 'unsupported'
                    from unreal_harness.providers.routing import Ledger
                    planner.ledger = Ledger()
                    if planned:
                        from unreal_harness.planning.prompt_plan import run_prompt
                        result = run_prompt(agent, case['task'], read_only=case.get('read_only', False))
                    else:
                        result = agent.run(case["task"], read_only=case.get("read_only", False))
                    responses = []
                    if case.get("expected", "success") == "success":
                        responses = [transport.submit({"commands": [criterion["command"]]}) for criterion in case["criteria"]]
                    graded = score(case, result, responses)
                    if transport.mutation_denied:
                        graded.update(success=False, attempted_mutation=True)
                    if case.get('inject_known_failure'):
                        graded['success'] = graded['success'] and transport.fault_injected
                record = {"id": case["id"], "trial": trial, "namespace": namespace, "task": case["task"],
                          **graded, "agent_result": result, "golden_results": responses, "metrics": case_metrics(result, agent.events),
                          "reopen_required": bool(case.get("reopen")),
                          "reopen": {"status": "pending" if args.reopen and case.get("reopen") else "not_requested"},
                          'known_failure_injected': transport.fault_injected, "elapsed_seconds": time.monotonic() - started}
            except (ValueError, RuntimeError, OSError) as exc:
                record = {"id": case["id"], "trial": trial, "namespace": namespace, "task": case["task"],
                          "success": False, "error": str(exc), "agent_result": result,
                          "metrics": {**case_metrics(result, agent.events if result is not None else []), "stop_reason": str(exc)},
                          "reopen_required": bool(case.get("reopen")), "reopen": {"status": "not_run"},
                          "elapsed_seconds": time.monotonic() - started}
            events = trace if planned else (agent.events if result is not None else [])
            if planned:
                record['metrics'].update(case_metrics(result, events))
                if record.get('error'):
                    record['metrics']['stop_reason'] = record['error']
                record['metrics']['model_requests'] = sum(e.get('kind') == 'model_request' for e in events)
                record['metrics']['format_fallbacks'] = sum(e.get('kind') == 'model_format_retry' for e in events)
                record['metrics']['model_failovers'] = sum(e.get('kind') == 'model_failover' for e in events)
                record['metrics']['recovery_attempts'] = sum(e.get('kind') == 'recovery_decision' for e in events)
                record['stage_ids'] = list(dict.fromkeys(e['task_id'] for e in events if e.get('task_id')))
            if events:
                kinds = {e.get('kind') for e in events}
                record['behavior_evidence'] = {
                    'intervention': bool(kinds & {'clarification_requested', 'approval_required', 'operator_pause'})
                                    or (result or {}).get('phase') in {'approval_required', 'approval_denied', 'clarification'},
                    'loop_detected': bool(kinds & {'recovery_duplicate', 'inspection_repeated'})
                                     or (result or {}).get('phase') == 'stagnation',
                    'recovery_attempted': bool(record['metrics']['recovery_attempts']) or transport.fault_injected}
            requests = {e['document']['run_id']: e['document'] for e in events
                        if e.get('kind') == 'unreal_request' and e.get('document', {}).get('run_id')}
            confirmations = []
            for event in events:
                if event.get('kind') != 'unreal_response':
                    continue
                reply = event.get('result', {})
                document = requests.get(event.get('request_id'))
                if not document or document.get('dry_run') or reply.get('run_id') != document['run_id']:
                    continue
                # Fault injection has no native audit and must never count as Editor execution.
                if not reply.get('audit_path'):
                    continue
                confirmations.append({'run_id': document['run_id'], 'audit_path': reply['audit_path'],
                                      'commands': reply.get('commands', [])})
            record['release_evidence'] = {
                'version': 1, 'source': 'run_agent_evals',
                'model_requests': sum(e.get('kind') == 'model_request' for e in events),
                'model_responses': sum(e.get('kind') == 'model_response' for e in events),
                'native_confirmations': confirmations}
            if case.get('required_tools'):
                used = {cmd['action'] for event in events if event.get('kind') == 'unreal_request'
                        and not event['document'].get('dry_run') for cmd in event['document']['commands']}
                record.update(required_tools=case['required_tools'], missing_tools=sorted(set(case['required_tools']) - used))
            record['context_compactions'] = sum(e.get('kind') == 'context_snapshot' and bool(e.get('compacted')) for e in events)
            record['hook_failures'] = sum(e.get('kind') == 'hook_result' and not e.get('success') for e in events)
            pending = record["reopen"]["status"] == "pending" and record["success"]
            if pending:
                record["success"] = False  # Only a completed reopen can confirm persistence.
            elif record["reopen"]["status"] == "pending":
                record["reopen"] = {"status": "not_run", "reason": "Live checks failed"}
            records.append(record)
            summary = {"run_id": run_id, "model": planner.model, "harness_guide_version": GUIDE_VERSION,
                       "features": {"compaction": not args.no_compaction, "project_skills": not args.no_skills, "goal_plan": planned,
                                    "hooks": [h["name"] for h in hooks.entries] if hooks else []},
                       "project": str(project),
                       'mode': 'B+C: real inference AND real Unreal execution; injected faults are labeled',
                       'model_profile': planner.profile, 'server_metadata': planner.server_capabilities.get('model_info'),
                       'unverified_quantization_label': args.quantization_label,
                       "requested": requested, "completed": len(records),
                       "model_inference_tested": any(r['metrics']['model_requests'] > 0 for r in records),
                       "cases": records, "disposable_project": bool(args.disposable), "reopen_requested": args.reopen}
            save_report(output, summary)
            label = "PENDING" if pending else "PASS" if record["success"] else "FAIL"
            print("{} {} trial {}".format(label, case["id"], trial))
            if transport.pending_path.exists():
                print("Stopped: an unacknowledged request requires review. Remaining cases were not run.")
                print("Report: " + str(output))
                return 1
            if args.fail_fast and not pending and not record["success"]:
                print("Stopped after the first failure. Report: " + str(output))
                return 1
    if not args.reopen:
        print("Prompt success rate: {}/{}; report: {}".format(summary["passed"], requested, output))
    return 0 if summary["passed"] == requested else 1


if __name__ == "__main__":
    raise SystemExit(main())
