#!/usr/bin/env python3
"""Evaluate dimensional verification on explicit synthetic geometry fixtures."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unreal_harness.unreal.spatial.dimensions import extract_dimensions, validate_dimension_plan, verify_dimensions


def evaluate(suite):
    cases = suite['cases']
    if not cases or len({c['id'] for c in cases}) != len(cases):
        raise ValueError('Expected a nonempty suite with unique case IDs')
    rows = []
    for case in cases:
        reply = {'success': True, 'commands': [{'id': 'read', 'action': 'level.inspect', 'success': True,
                                               'data': {'actors': case['actors'], 'truncated': False}}]}
        checks = verify_dimensions(case['task'], [reply])
        declared = bool(checks) and all(check['success'] for check in checks)
        plan = [{'id': 'create' + str(i), 'action': 'level.create_primitive', 'arguments': {
            'shape': actor['primitive'], 'actor_label': actor['label'],
            'transform': {'scale': [v * 2 / 100 for v in actor['bounds']['extent']]}}}
                for i, actor in enumerate(case['actors'])]
        rows.append({'id': case['id'], 'expected_success': case['expected_success'],
                     'baseline_declared_success': case.get('baseline_declared_success', True),
                     'declared_success': declared, 'plan_rejected': bool(validate_dimension_plan(case['task'], plan)),
                     'extraction_correct': extract_dimensions(case['task'])['dimensions_cm'] == case['dimensions_cm']})
    negative = sum(not row['expected_success'] for row in rows)
    baseline_false = sum(row['baseline_declared_success'] and not row['expected_success'] for row in rows)
    guarded_false = sum(row['declared_success'] and not row['expected_success'] for row in rows)
    correct = sum(row['declared_success'] == row['expected_success'] and row['extraction_correct'] for row in rows)
    return {'mode': 'synthetic deterministic fixtures; no model inference or Unreal execution',
            'cases': len(rows), 'correct_decisions': correct, 'decision_accuracy': correct / len(rows) if rows else 0,
            'baseline': {'false_success_count': baseline_false, 'false_success_rate_on_incorrect_results': baseline_false / negative if negative else 0},
            'independent_verification': {'false_success_count': guarded_false, 'false_success_rate_on_incorrect_results': guarded_false / negative if negative else 0},
            'results': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--suite', type=Path, default=ROOT / 'evals/dimension-tasks.json')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = evaluate(json.loads(args.suite.read_text(encoding='utf-8-sig')))
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    print(json.dumps({k: v for k, v in result.items() if k != 'results'}, ensure_ascii=False, indent=2))
    return 0 if result['correct_decisions'] == result['cases'] else 1


if __name__ == '__main__':
    sys.exit(main())
