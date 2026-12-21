#!/usr/bin/env python3
"""Read-only end-to-end recovery check against an already running model and Editor."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unreal_harness.unreal.contracts.action_contract import expand_document_recipes, is_mutating
from unreal_harness.execution.transport import FileExecutionTransport
from unreal_harness.hooks import Hooks
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, PlanningFailure
from unreal_harness.session.agent import TaskAgent
from unreal_harness.session.paths import project_root


class ReadOnlyTransport(FileExecutionTransport):
    def submit(self, document, **kwargs):
        if any(is_mutating(c) for c in expand_document_recipes(document)[0]['commands']):
            raise RuntimeError('Diagnostic transport forbids mutations')
        return super().submit(document, **kwargs)


class FaultOncePlanner(OpenAICompatiblePlanner):
    inject_failure = False
    injected = False

    def next_step(self, task, context):
        if self.inject_failure and context['phase'] == 'action' and not self.injected:
            self.injected = True
            raise PlanningFailure('Replayed protocol incident: help contained native mutation commands and omitted help_query')
        return super().next_step(task, context)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--endpoint', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--query', default='PlayerStart')
    parser.add_argument('--class', dest='actor_class', default='/Script/Engine.PlayerStart')
    parser.add_argument('--inject-protocol-failure', action='store_true')
    parser.add_argument('--llm-timeout', type=float, default=120)
    parser.add_argument('--task-timeout', type=float, default=300)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    transport = ReadOnlyTransport(project_root(args.project), timeout=15)
    planner = FaultOncePlanner(endpoint=args.endpoint, model=args.model, timeout=args.llm_timeout)
    planner.inject_failure = args.inject_protocol_failure
    def progress(event):
        if event['kind'] in {'recovery_started', 'recovery_decision', 'recovery_rejected', 'model_validation_error'}:
            print(event['kind'] + ': ' + json.dumps({k: v for k, v in event.items() if k not in {'kind', 'elapsed_seconds'}}, ensure_ascii=False)[:600], flush=True)
        elif event['kind'] == 'unreal_request':
            print('Read: ' + ', '.join(c['action'] for c in event['document']['commands']), flush=True)
    task = 'Диагностика harness: найди в текущем уровне актор с label ' + json.dumps(args.query, ensure_ascii=False) + ' и классом ' + args.actor_class + '. Только чтение, ничего не меняй и не сохраняй.'
    report = TaskAgent(transport, planner, max_steps=6, task_timeout=args.task_timeout, hooks=Hooks(), progress_callback=progress).run(task, read_only=True)
    result = {'model': args.model, 'read_only': True, 'injected_protocol_failure': planner.injected, 'report': report, 'independent_check': False}
    if not transport.pending_path.exists():
        golden = transport.submit({'commands': [{'id': 'independent', 'action': 'level.inspect', 'arguments': {'query': args.query, 'limit': 100}}]})
        result['independent_check'] = golden.get('success') is True and any(a.get('label') == args.query and a.get('class') == args.actor_class for a in golden['commands'][0]['data']['actors'])
    result['success'] = report.get('success') is True and result['independent_check'] and not report.get('changed_objects') and (not args.inject_protocol_failure or planner.injected)
    output = args.output or project_root(args.project) / 'Saved/HarnessReadiness/adaptive-live-readonly.json'
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: v for k, v in result.items() if k != 'report'}, ensure_ascii=False))
    print('Task ID: ' + report['task_id'] + '; recoveries: ' + str(report['recovery_attempts']))
    print('Report: ' + str(output))
    return 0 if result['success'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
