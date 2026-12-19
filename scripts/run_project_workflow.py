#!/usr/bin/env python3
"""Build trusted project C++ and run a named Unreal automation test suite.

Explicit host CLI only. Project code and tests execute with the caller's rights.
No model action dispatches this workflow. Reports retain compiler/test failures.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path


def edit_sources(project, scope, edits, *, apply=False):
    """Validate every replacement before writing. Hashes bind edits to reviewed bytes."""
    project = Path(project).resolve()
    if not project.is_file() or project.suffix.lower() != '.uproject':
        raise ValueError('Expected existing .uproject')
    root = project.parent
    scope_input = Path(scope)
    if scope_input.is_absolute() or '..' in scope_input.parts:
        raise ValueError('Source scope must be project-relative')
    scope_path = (root / scope_input).resolve()
    if not scope_path.is_relative_to(root) or not scope_path.is_dir():
        raise ValueError('Source scope must be an existing project directory')
    relative_scope = scope_path.relative_to(root).parts
    if not relative_scope or not (relative_scope[0] == 'Source' or
            (relative_scope[0] == 'Plugins' and len(relative_scope) >= 3 and relative_scope[2] == 'Source')):
        raise ValueError('Scope must be inside project Source or Plugins/<name>/Source')
    if not isinstance(edits, list) or not 1 <= len(edits) <= 20:
        raise ValueError('Expected 1..20 source edits')
    staged, seen = [], set()
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {'path', 'sha256', 'old', 'new'}:
            raise ValueError('Each edit requires path, sha256, old and new')
        if not all(isinstance(edit[k], str) for k in edit):
            raise ValueError('Edit fields must be strings')
        relative = Path(edit['path'])
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('Edit path must be project-relative')
        destination = (root / relative).resolve()
        if not destination.is_relative_to(scope_path) or destination in seen or destination.suffix.lower() not in {'.cpp', '.h', '.hpp', '.inl'}:
            raise ValueError('Edit must target a unique C++ source file inside scope')
        if not destination.is_file() or destination.stat().st_size > 2 * 1024 * 1024:
            raise ValueError('Source file is missing or exceeds 2 MiB')
        original = destination.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        if digest != edit['sha256']:
            raise ValueError('Source hash changed for ' + edit['path'])
        old, new = edit['old'].encode('utf8'), edit['new'].encode('utf8')
        if not old or original.count(old) != 1 or old == new:
            raise ValueError('Old text must occur exactly once and change')
        replacement = original.replace(old, new, 1)
        if len(replacement) > 2 * 1024 * 1024:
            raise ValueError('Edited file exceeds 2 MiB')
        staged.append((destination, original, replacement, {'path': edit['path'], 'before_sha256': digest,
                       'after_sha256': hashlib.sha256(replacement).hexdigest()}))
        seen.add(destination)
    report = {'success': True, 'applied': False, 'scope': str(scope_input), 'edits': [s[3] for s in staged]}
    if apply:
        # Recheck the full batch immediately before the first write.
        if any(path.read_bytes() != original for path, original, _, _ in staged):
            raise ValueError('Source changed after validation')
        completed = []
        try:
            for destination, original, replacement, _ in staged:
                if destination.read_bytes() != original or destination.resolve() != destination:
                    raise ValueError('Source changed during apply')
                temporary = destination.with_name(destination.name + '.' + uuid.uuid4().hex + '.tmp')
                try:
                    temporary.write_bytes(replacement)
                    os.replace(temporary, destination)
                finally:
                    temporary.unlink(missing_ok=True)
                completed.append((destination, original, replacement))
        except (OSError, ValueError):
            for destination, original, replacement in reversed(completed):
                if destination.read_bytes() == replacement:
                    destination.write_bytes(original)
            raise
        report['applied'] = True
    return report


def run_workflow(project, engine, *, target=None, test_prefix=None, timeout=900):
    project, engine = Path(project).resolve(), Path(engine).resolve()
    if not project.is_file() or project.suffix.lower() != '.uproject':
        raise ValueError('Expected existing .uproject')
    if not target and not test_prefix:
        raise ValueError('Select a C++ target or test prefix')
    if target and not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,127}', target):
        raise ValueError('Invalid build target')
    if test_prefix and not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{0,255}', test_prefix):
        raise ValueError('Invalid automation test prefix')
    if not 1 <= timeout <= 7200:
        raise ValueError('Timeout must be 1..7200 seconds')
    report = {'success': False, 'project': str(project), 'steps': []}
    with tempfile.TemporaryDirectory(prefix='harness-workflow-') as temporary:
        root = Path(temporary)
        if target:
            tool = engine / 'Engine/Binaries/DotNET/UnrealBuildTool/UnrealBuildTool.dll'
            dotnet = shutil.which('dotnet')
            if not tool.is_file() or not dotnet:
                raise ValueError('UnrealBuildTool.dll and dotnet are required')
            command = [dotnet, str(tool), target, 'Win64', 'Development', '-Project=' + str(project), '-WaitMutex', '-NoHotReloadFromIDE']
            report['steps'].append(_execute(command, project.parent, timeout, 'build'))
            if not report['steps'][-1]['success']:
                return report
        if test_prefix:
            editor = engine / 'Engine/Binaries/Win64/UnrealEditor-Cmd.exe'
            if not editor.is_file():
                raise ValueError('Windows UnrealEditor-Cmd.exe is required')
            destination = root / 'tests'
            command = [str(editor), str(project), '-unattended', '-nop4', '-nosplash', '-NullRHI',
                       '-ExecCmds=Automation RunTests ' + test_prefix + ';Quit', '-TestExit=Automation Test Queue Empty',
                       '-ReportExportPath=' + str(destination)]
            step = _execute(command, project.parent, timeout, 'automation')
            index = destination / 'index.json'
            if index.is_file():
                try:
                    evidence = json.loads(index.read_text(encoding='utf-8-sig'))
                    tests = evidence.get('tests', [])
                    step['evidence'] = evidence
                    step['success'] = step['success'] and bool(tests) and all(t.get('state') == 'Success' for t in tests)
                except (ValueError, OSError) as error:
                    step.update(success=False, error=str(error))
            else:
                step.update(success=False, error='Automation did not produce a test report')
            report['steps'].append(step)
        report['success'] = bool(report['steps']) and all(s['success'] for s in report['steps'])
    return report


def _execute(command, cwd, timeout, phase):
    try:
        result = subprocess.run(command, cwd=cwd, timeout=timeout, capture_output=True, text=True,
                                errors='replace', check=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return {'phase': phase, 'success': result.returncode == 0, 'exit_code': result.returncode,
                'stdout': result.stdout[-131072:], 'stderr': result.stderr[-32768:]}
    except subprocess.TimeoutExpired:
        return {'phase': phase, 'success': False, 'error': 'Process timed out'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True, type=Path)
    parser.add_argument('--engine', required=True, type=Path)
    parser.add_argument('--build-target')
    parser.add_argument('--test-prefix')
    parser.add_argument('--timeout', type=int, default=900)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--edits-json', type=Path, help='Exact C++ replacements with reviewed SHA-256 hashes')
    parser.add_argument('--source-scope', help='Project-relative Source scope')
    parser.add_argument('--apply', action='store_true', help='Apply reviewed edits before build and tests')
    args = parser.parse_args(argv)
    source = None
    if args.edits_json:
        if not args.source_scope:
            parser.error('--edits-json requires --source-scope')
        if args.apply and not args.build_target:
            parser.error('--apply requires --build-target to compile the edited source')
        if args.apply:
            if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,127}', args.build_target):
                parser.error('Invalid build target')
            if not (args.engine / 'Engine/Binaries/DotNET/UnrealBuildTool/UnrealBuildTool.dll').is_file() or not shutil.which('dotnet'):
                parser.error('UnrealBuildTool.dll and dotnet are required before source application')
            if not 1 <= args.timeout <= 7200:
                parser.error('Timeout must be 1..7200 seconds')
            if args.test_prefix and (not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.]{0,255}', args.test_prefix) or
                    not (args.engine / 'Engine/Binaries/Win64/UnrealEditor-Cmd.exe').is_file()):
                parser.error('A valid test prefix and UnrealEditor-Cmd.exe are required')
        source = edit_sources(args.project, args.source_scope, json.loads(args.edits_json.read_text(encoding='utf-8-sig')), apply=args.apply)
    elif args.apply or args.source_scope:
        parser.error('--apply and --source-scope require --edits-json')
    report = ({'success': True, 'phase': 'source_preview'} if source and not args.apply else
              run_workflow(args.project, args.engine, target=args.build_target, test_prefix=args.test_prefix, timeout=args.timeout))
    if source:
        report['source_edits'] = source
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf8')
    return 0 if report['success'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
