"""Run real planning and native reads/preflight, stopping before any mutation."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unreal_harness.unreal.contracts.action_contract import is_mutating
from unreal_harness.execution.transport import FileExecutionTransport
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.session.agent import TaskAgent


class PreviewPlanner(OpenAICompatiblePlanner):
    def recover_step(self, task, context, failure):
        if failure.get('category') == 'execution' and any(c.get('error_code') == 'preview_only' for c in failure.get('commands', [])):
            return {'strategy': 'stop', 'reason': 'Native preflight passed; diagnostic intentionally stopped before mutation'}
        return super().recover_step(task, context, failure)


class PreviewTransport:
    """Not a resumable task transport: never records a fictitious pending request."""
    def __init__(self, transport):
        self.transport, self.timeout = transport, transport.timeout
        self.proposed = None
        self.preflight = None
    def session(self):
        return self.transport.session()
    def submit(self, document, **kwargs):
        writes = any(is_mutating(c) for c in document['commands'])
        if writes and not document.get('dry_run'):
            self.proposed = document
            return {'success': False, 'execution_status': 'not_executed', 'changed_objects': [],
                    'commands': [{'id': c['id'], 'action': c['action'], 'success': False,
                                  'error_code': 'preview_only', 'error': 'Diagnostic stops before mutation', 'changed_objects': []}
                                 for c in document['commands']]}
        result = self.transport.submit(document, **kwargs)
        if writes:
            self.preflight = result
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--endpoint', default='http://127.0.0.1:1234/v1')
    parser.add_argument('--task', required=True)
    parser.add_argument('--output', type=Path, default=ROOT / 'Saved/HarnessReadiness/task-plan-live.json')
    args = parser.parse_args()
    planner = PreviewPlanner(endpoint=args.endpoint, model=args.model, profile={'timeout': 90, 'server_kind': 'lmstudio'})
    transport = PreviewTransport(FileExecutionTransport(args.project, timeout=30))
    events = []
    def progress(event):
        events.append(event)
        if event.get('kind') in {'agent_step', 'model_error', 'model_validation_error'}:
            print(json.dumps({k: event[k] for k in ('kind', 'step', 'error') if k in event}, ensure_ascii=False), flush=True)
    report = TaskAgent(transport, planner, max_steps=12, task_timeout=300, progress_callback=progress).run(args.task)
    passed = bool(transport.proposed and transport.preflight and transport.preflight.get('success'))
    result = {'mode': 'B+C planning preview; real model and native reads/preflight; NO mutations executed',
              'planning_reached_valid_native_mutation': passed, 'user_task_completed': False,
              'proposed_document': transport.proposed, 'native_preflight': transport.preflight,
              'report': report, 'events': events}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'planning_preview_passed': passed, 'user_task_completed': False, 'report': str(args.output)}, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == '__main__':
    raise SystemExit(main())
