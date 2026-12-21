"""Real inference routing only; never contacts Unreal or executes a proposed action."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.contracts.catalog import resolve_selection
from unreal_harness.policy import read_catalog
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, connection_settings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', default='http://127.0.0.1:1234/v1')
    parser.add_argument('--model', required=True)
    parser.add_argument('--timeout', type=float, default=90)
    parser.add_argument('--output', type=Path, default=ROOT / 'Saved/HarnessReadiness/workflow-routing.json')
    args = parser.parse_args()
    planner = OpenAICompatiblePlanner(endpoint=args.endpoint, model=args.model, profile={'timeout': args.timeout})
    _, headers = connection_settings(args.endpoint, None)
    catalog = describe_contract()
    # Regression inputs only. Production code has no phrase/object dispatch.
    cases = [('сделай шар посередине карты', 'level.spawn_actor', 'level.inspect'),
             ('Создай новый материал с металлической поверхностью', 'material.create', 'content.list'),
             ('Move the selected objects upward in the current level', 'level.set_actor_transform', 'level.inspect')]
    records = []
    for task, expected_action, expected_read in cases:
        try:
            selected = planner._select_actions(task, catalog, headers)
            reads = resolve_selection(read_catalog(catalog), selected, task=task, read_only=True)
            record = {'task': task, 'selected': sorted(selected), 'research_tools': [m['name'] for m in reads],
                      'success': expected_action in selected and expected_read in {m['name'] for m in reads}}
        except (RuntimeError, ValueError, OSError) as exc:
            record = {'task': task, 'success': False, 'error': str(exc)}
        records.append(record)
        print(json.dumps(record, ensure_ascii=False), flush=True)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps({'mode': 'B routing only; no native execution', 'model': args.model,
            'cases': records, 'metrics': planner.metrics}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return 0 if all(r['success'] for r in records) else 1


if __name__ == '__main__':
    raise SystemExit(main())
