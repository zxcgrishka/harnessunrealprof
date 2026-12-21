"""Validate recorded live release evidence without starting a model or Unreal."""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unreal_harness.unreal.contracts.action_contract import ACTION_METADATA


def validate_reports(reports):
    coverage = dict(model=False, unreal=False, mutation=False, recovery=False, gameplay=False, reopen=False)
    errors = []
    seen_runs = set()
    for report in reports:
        if not isinstance(report, dict):
            errors.append('Invalid report object')
            continue
        cases = report.get('cases', [])
        if (not isinstance(cases, list) or not cases or report.get('completed') != report.get('requested')
                or report.get('completed') != len(cases) or report.get('model_inference_tested') is not True
                or not report.get('model') or not report.get('project')):
            errors.append('Incomplete report or missing live inference provenance')
            continue
        for case in cases:
            if case.get('success') is not True or case.get('error'):
                errors.append('Case did not pass: ' + str(case.get('id')))
                continue
            agent = case.get('agent_result') or {}
            if agent.get('success') is not True:
                # A correctly declined negative test cannot prove a positive workflow.
                if agent.get('phase') != 'unsupported' or case.get('known_failure_injected'):
                    errors.append('Missing successful agent result: ' + str(case.get('id')))
                continue
            checks = case.get('checks', [])
            if not checks or any(c.get('success') is not True for c in checks):
                errors.append('Successful agent case lacks passing independent checks')
                continue
            evidence = case.get('release_evidence', {})
            if evidence.get('source') != 'run_agent_evals' or evidence.get('version') != 1:
                errors.append('Case lacks versioned live evidence: ' + str(case.get('id')))
                continue
            model = (type(evidence.get('model_requests')) is int and evidence['model_requests'] > 0
                     and type(evidence.get('model_responses')) is int and evidence['model_responses'] > 0)
            coverage['model'] |= model
            native_actions = []
            inline_compiled, inspected = set(), set()
            play_asserted = False
            for receipt in evidence.get('native_confirmations', []):
                run_id = receipt.get('run_id')
                if not run_id or not receipt.get('audit_path') or run_id in seen_runs:
                    errors.append('Missing or reused native confirmation ID')
                    continue
                seen_runs.add(run_id)
                for command in receipt.get('commands', []):
                    if command.get('success') is True and not command.get('skipped'):
                        if command.get('action') in ACTION_METADATA:
                            native_actions.append(command['action'])
                            data = command.get('data') or {}
                            if data.get('compile_status') == 'BS_UP_TO_DATE':
                                if command['action'] == 'blueprint.edit' and data.get('compiled') is True and data.get('blueprint'):
                                    inline_compiled.add(data['blueprint'].split('.')[0])
                                if command['action'] == 'blueprint.inspect' and data.get('path'):
                                    inspected.add(data['path'].split('.')[0])
                            if command['action'] == 'gameplay.verify_startup':
                                steps = (command.get('data') or {}).get('steps', [])
                                play_asserted |= bool(steps) and all(step.get('passed') is True for step in steps) and any(
                                    str(step.get('kind', '')).startswith('assert_') for step in steps)
            missing = set(case.get('required_tools', [])) - set(native_actions)
            if inline_compiled & inspected:
                missing.discard('blueprint.compile')
            if missing:
                errors.append('Missing successful native actions for ' + str(case.get('id')) + ': ' + ', '.join(sorted(missing)))
                continue
            coverage['unreal'] |= bool(native_actions) and model
            mutation = any(ACTION_METADATA[a].get('mutates') for a in native_actions
                           if a not in {'gameplay.verify_startup', 'project.save', 'asset.save'}) and model
            coverage['mutation'] |= mutation
            coverage['recovery'] |= (mutation and case.get('known_failure_injected') is True
                                     and case.get('metrics', {}).get('recovery_attempts', 0) > 0)
            coverage['gameplay'] |= model and play_asserted
            reopened = case.get('reopen', {})
            result = reopened.get('result', {})
            checks = reopened.get('checks', [])
            coverage['reopen'] |= (model and mutation and reopened.get('status') == 'completed'
                and reopened.get('success') is True and result.get('success') is True
                and bool(result.get('run_id')) and bool(result.get('audit_path'))
                and not result.get('changed_objects') and bool(checks)
                and all(c.get('success') is True for c in checks))
    errors.extend('Missing live coverage: ' + key for key, value in coverage.items() if not value)
    return {'success': not errors, 'coverage': coverage, 'errors': errors}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('reports', nargs='+', type=Path)
    args = parser.parse_args(argv)
    try:
        result = validate_reports([json.loads(p.read_text(encoding='utf-8-sig')) for p in args.reports])
    except (OSError, ValueError, TypeError, KeyError) as exc:
        result = {'success': False, 'errors': [str(exc)]}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['success'] else 1


if __name__ == '__main__':
    sys.exit(main())
