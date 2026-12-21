"""Re-read successful asset evaluations in one fresh, read-only Unreal process."""
import argparse
import json
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.run_ue_smoke_test import resolve_editor
from unreal_harness.verification.acceptance import evaluate_criteria
from unreal_harness.unreal.contracts.action_contract import validate_document
from unreal_harness.diagnostics.evaluation import load_suite, render
from unreal_harness.execution.transport import validate_response

ASSET_READS = {'material.inspect', 'object.inspect', 'blueprint.inspect', 'blueprint.graph.inspect'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--editor-cmd', type=Path)
    parser.add_argument('--suite', type=Path, default=ROOT / 'evals/agent-tasks.json')
    parser.add_argument('--report', action='append', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    project = args.project.resolve(strict=True)
    installed = project.parent / 'Content/Python'
    cases = {c['id']: c for c in load_suite(args.suite)['cases']}
    criteria, labels = [], []
    for report in args.report:
        for record in json.loads(report.read_text(encoding='utf-8-sig'))['cases']:
            case = cases.get(record['id'])
            namespace = record['namespace']
            if (not record['success'] or not case or case.get('read_only')
                    or not namespace.startswith('/Game/HarnessAgentEvals/')):
                continue
            for check in render(case.get('criteria', []), namespace):
                command = check['command']
                if command['action'] not in ASSET_READS:
                    continue
                # File-existence checks are already done in the live editor;
                # this isolated executor has a different script directory.
                command['id'] = f'cold_{len(criteria)}'
                check['id'] = command['id']
                criteria.append(check)
                labels.append({'case': record['id'], 'namespace': namespace, 'source': str(report)})
    if not criteria:
        parser.error('No successful asset checks found in the supplied reports')
    run_id = 'cold_' + uuid.uuid4().hex
    document = {'format_version': '1.0', 'run_id': run_id, 'commands': [c['command'] for c in criteria]}
    validate_document(document)
    work = args.output.resolve().parent / run_id
    work.mkdir(parents=True)
    for name in ('execute_actions.py', 'action_contract.py', 'backend_registry.py', 'mcp_proxy.py'):
        shutil.copy2(installed / name, work / name)
    (work / 'actions.json').write_text(json.dumps(document, ensure_ascii=False), encoding='utf-8')
    argv = [str(resolve_editor(args.editor_cmd)), str(project), '-run=pythonscript',
            f'-script={work / "execute_actions.py"}', '-NullRHI', '-unattended', '-nop4', '-nosplash',
            f'-abslog={work / "Unreal.log"}']
    with (work / 'stdout.log').open('wb') as log:
        proc = subprocess.run(argv, cwd=project.parent, stdout=log, stderr=subprocess.STDOUT,
                              timeout=180, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    result_path = work / 'result.json'
    if not result_path.is_file():
        raise RuntimeError(f'Unreal did not return a result (exit {proc.returncode}); see {work}')
    result = validate_response(json.loads(result_path.read_text(encoding='utf-8-sig')), document)
    checked = evaluate_criteria(criteria, [result] * len(criteria))
    success = proc.returncode == 0 and not result.get('changed_objects') and all(c['success'] for c in checked)
    summary = {'success': success, 'mode': 'fresh Unreal process, asset reads only',
               'exit_code': proc.returncode, 'native_result': str(result_path),
               'checks': [{**label, **check} for label, check in zip(labels, checked)]}
    args.output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f'Cold package read-back: {sum(c["success"] for c in checked)}/{len(checked)}; {args.output}')
    return 0 if success else 1


if __name__ == '__main__':
    raise SystemExit(main())
