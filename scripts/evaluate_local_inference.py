"""B: real model inference against a simulated world with independent golden checks."""
import argparse
import json
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from benchmark_scenarios import Simulation, scenarios, golden_state
from unreal_harness.unreal.contracts.action_contract import ACTION_METADATA
from unreal_harness.verification.acceptance import evaluate_criteria
from unreal_harness.unreal.recipes import Recipe, command
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.session.agent import TaskAgent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', required=True)
    parser.add_argument('--model', required=True)
    parser.add_argument('--model-profile', type=json.loads, default={'server_kind': 'lmstudio'})
    parser.add_argument('--quantization-label', help='User label, NOT a verified measurement')
    parser.add_argument('--case', action='append', choices=[c[0] for c in scenarios()], help='Run only selected cases')
    parser.add_argument('--task-timeout', type=float, default=300)
    parser.add_argument('--llm-timeout', type=float, help='Override per-request timeout in the profile')
    parser.add_argument('--output', type=Path, default=ROOT / 'Saved/HarnessReadiness/inference-simulation.json')
    args = parser.parse_args()
    if args.llm_timeout is not None:
        args.model_profile = dict(args.model_profile, timeout=args.llm_timeout)
    planner = OpenAICompatiblePlanner(endpoint=args.endpoint, model=args.model, profile=args.model_profile)
    records = []
    trace = args.output.with_name(args.output.stem + '-' + uuid.uuid4().hex[:8] + '.events.jsonl')
    trace.parent.mkdir(parents=True, exist_ok=True)
    def progress(event):
        with trace.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(event, ensure_ascii=False) + '\n')
        if event.get('kind') in {'model_validation_error', 'recovery_started', 'model_error'}:
            print(event['kind'] + ': ' + str(event.get('error', event.get('failure', '')))[:300], flush=True)
    available_cases = {c[0]: c for c in scenarios()}
    selected_cases = [available_cases[name] for name in args.case] if args.case else scenarios()
    for name, task, intent in selected_cases:
        print('RUN ' + name, flush=True)
        world = Simulation(name)
        # Real inference sees only the actions this simulation actually implements.
        world.available_actions = {'system.capabilities', 'content.list', 'content.create_folder', 'material.create',
                                   'material.inspect', 'material_instance.set_parameters', 'object.inspect', 'level.inspect', 'level.spawn_actor'}
        if name == 'two_objects':
            criteria = [{'id': actor, 'description': actor, 'command': command('level.inspect', {}), 'path': 'actors',
                         'operator': 'contains', 'value': {'label': actor}} for actor in ('Sphere_A', 'Sphere_B')]
        else:
            criteria = Recipe(intent, task, set(ACTION_METADATA)).criteria
        report = TaskAgent(world, planner, max_steps=12, task_timeout=args.task_timeout, progress_callback=progress).run(task, read_only=name in {'object_read', 'large_read'})
        independent_state = golden_state(world, name, intent)
        responses = [world.submit({'commands': [c['command']]}) for c in criteria]
        checks = evaluate_criteria(criteria, responses)
        passed = report['success'] and independent_state and all(c['success'] for c in checks) and (name != 'command_failure' or world.failures == 1)
        records.append({'scenario': name, 'success': passed, 'report': report, 'golden_checks': checks,
                        'injected_known_failures': world.failures, 'independent_state_check': independent_state})
        summary = {'mode': 'B: real inference, simulated tool execution', 'real_llm': True, 'real_unreal': False,
                   'model': args.model, 'endpoint': args.endpoint, 'profile': planner.profile,
                   'server_metadata': planner.server_capabilities.get('model_info'),
                   'unverified_quantization_label': args.quantization_label, 'cases': records}
        summary['trace_path'] = str(trace)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(('PASS ' if passed else 'FAIL ') + name, flush=True)
    print('Report: ' + str(args.output))
    return 0 if all(r['success'] for r in records) else 1


if __name__ == '__main__':
    raise SystemExit(main())
