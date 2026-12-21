"""Exercise simple scene edits and independent native read-back.

Requires --execute: adds one clearly labelled test cube without saving the map.
Native mode uses scripted model messages through the real provider/controller;
model mode uses the configured running API. Neither starts a model server.
"""
import argparse
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unreal_harness.execution.transport import FileExecutionTransport
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.session.agent import TaskAgent
from unreal_harness.verification.checks import equivalent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--mode', choices=['native', 'model'], required=True)
    parser.add_argument('--model')
    parser.add_argument('--endpoint', default='http://127.0.0.1:1234/v1')
    parser.add_argument('--execute', action='store_true', required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.mode == 'model' and not args.model:
        parser.error('--model is required for model mode')
    label = 'HarnessCheck_' + uuid.uuid4().hex[:8]
    destination = [400, 500, 100]
    scale = [1, 2, 1]
    task = ('Создай один куб с меткой "' + label + '" в location=[0,0,100], '
            'затем перемести этот же куб в location=[400,500,100] и установи scale=[1,2,1]. Не сохраняй карту.')
    planner = OpenAICompatiblePlanner(endpoint=args.endpoint, model=args.model or 'scripted-native-check',
        profile={'probe_schema': args.mode == 'model', 'fast_path': False, 'timeout': 90})
    if args.mode == 'native':
        outputs = iter([{'commands': [
            {'id': 'place', 'action': 'level.create_primitive',
             'arguments': {'shape': 'cube', 'actor_label': label, 'transform': {'location': [0, 0, 100]}}},
            {'id': 'move', 'action': 'level.set_actor_transform',
             'arguments': {'actor_label': label, 'transform': {'location': destination, 'scale': scale}}},
        ]}, {'verdict': 'matches', 'reason': 'The proposed cube and both transforms match the explicit fixture.'}])
        planner._select_actions = lambda *unused: {'level.inspect', 'level.create_primitive', 'level.set_actor_transform'}
        planner._request = lambda *unused: {'choices': [{'message': {'content': json.dumps(next(outputs))}, 'finish_reason': 'stop'}]}
    transport = FileExecutionTransport(args.project, timeout=30)
    events = []
    def progress(event):
        events.append(event)
        if event.get('kind') in {'agent_step', 'model_error', 'model_validation_error'}:
            print(json.dumps({k: event[k] for k in ('kind', 'step', 'error') if k in event}, ensure_ascii=False), flush=True)
    with transport.session():
        report = TaskAgent(transport, planner, max_steps=10, task_timeout=300, progress_callback=progress).run(task)
        actual = transport.submit({'commands': [{'id': 'golden', 'action': 'level.inspect', 'arguments': {'query': label}}]})
    actors = actual.get('commands', [{}])[0].get('data', {}).get('actors', [])
    expected = {'label': label, 'primitive': 'cube', 'location': destination, 'scale': scale}
    golden = len(actors) == 1 and equivalent(actors[0], expected)
    result = {'mode': args.mode, 'real_model': args.mode == 'model', 'native_execution': True,
              'success': report.get('success') is True and golden, 'independent_state_check': golden,
              'test_actor_label': label, 'saved_map': False, 'report': report, 'read_back': actual, 'events': events}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: result[k] for k in ('mode', 'real_model', 'success', 'independent_state_check', 'test_actor_label')}, ensure_ascii=False))
    return 0 if result['success'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
