"""Verify persisted state in an isolated disk snapshot and a fresh Unreal process."""
import copy
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

from .acceptance import evaluate_criteria, validate_criteria
from ..unreal.contracts.action_contract import ACTION_METADATA, MAX_COMMANDS, is_mutating
from ..execution.transport import validate_response
from ..session.paths import project_root


def _process_error(clone, returncode):
    """Keep actionable Unreal diagnostics before the temporary snapshot disappears."""
    from ..diagnostics.observability import redact
    message = 'Reopen process failed with exit code ' + str(returncode)
    errors = []
    for path in (clone / 'Saved/Logs').glob('*.log'):
        with path.open(encoding='utf-8-sig', errors='replace') as stream:
            for line in stream:
                match = re.search(r'\b(Log\w+: (?:Fatal error|Error): .+)', line)
                if match:
                    detail = redact(match.group(1).strip().replace(str(clone), '<snapshot>'))[:400]
                    if detail not in errors:
                        errors.append(detail)
                        if len(errors) == 4:
                            break
        if len(errors) == 4:
            break
    return message + (' — ' + ' | '.join(errors) if errors else '')


def _inventory(root):
    # Windows TEMP can use an 8.3 alias while resolved files use long names.
    root = root.resolve()
    files = list(root.glob('*.uproject'))
    for folder in ('Content', 'Config', 'Plugins', 'Binaries', 'Source'):
        directory = root / folder
        if directory.exists():
            files.extend(p for p in directory.rglob('*') if p.is_file())
    result = {}
    for path in sorted(files):
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError('Reopen snapshot cannot follow linked project files')
        relative = path.relative_to(root)
        if any(p in {'Intermediate', 'Saved', 'harness.claims', '__pycache__'} for p in relative.parts):
            continue
        if relative.parent.as_posix() == 'Content/Python' and (
                relative.name in {'actions.json', 'result.json', 'harness.pending.json', 'harness.lock'}
                or relative.name.startswith(('harness.pending.', 'harness.claim.'))):
            continue
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        result[relative.as_posix()] = digest.hexdigest()
    return result


def _editor(explicit):
    candidates = [Path(explicit)] if explicit else []
    if os.environ.get('UNREAL_EDITOR_CMD'):
        candidates.append(Path(os.environ['UNREAL_EDITOR_CMD']))
    located = shutil.which('UnrealEditor-Cmd')
    if located:
        candidates.append(Path(located))
    candidates.append(Path('C:/Program Files/Epic Games/UE_5.8/Engine/Binaries/Win64/UnrealEditor-Cmd.exe'))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    raise ValueError('UnrealEditor-Cmd is required for independent persistence verification')


def verify_saved_state(project, criteria, history=(), *, editor=None, timeout=180):
    """Check concrete user predicates after loading persisted packages afresh.

    The child receives a private copy of project content, configuration, plugins and compiled modules. It cannot
    save or reload the artist's live world through the harness mailbox. Installed
    project plugins are trusted executable code, as in the main Editor.
    """
    report = {'success': False, 'mode': 'fresh_process_disk_snapshot', 'checks': []}
    try:
        root = project_root(project)
        projects = list(root.glob('*.uproject'))
        if len(projects) != 1:
            raise ValueError('Persistence verification requires exactly one .uproject')
        validate_criteria(criteria, set(ACTION_METADATA), max_criteria=MAX_COMMANDS)
        if any(is_mutating(c['command']) for c in criteria):
            raise ValueError('Reopen predicates must be read-only, including no Play sessions')
        executable = _editor(editor)
        before = _inventory(root)
        with tempfile.TemporaryDirectory(prefix='harness-reopen-') as temporary:
            clone = Path(temporary)
            for relative in before:
                destination = clone / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / relative, destination)
            if _inventory(root) != before or _inventory(clone) != before:
                raise ValueError('Project changed while snapshotting persisted state')
            runtime = clone / 'Content/Python'
            executor = runtime / 'execute_actions.py'
            if not executor.is_file():
                raise ValueError('Project executor is missing')
            # Do not register a second consumer or execute project startup work.
            (runtime / 'init_unreal.py').write_text('# isolated verification\n', encoding='utf8')
            document = {'run_id': uuid.uuid4().hex, 'commands': []}
            # Host-generated criteria may intentionally share a command object.
            # Isolate each copy before assigning its correlation ID.
            probes = [copy.deepcopy(c) for c in criteria]
            for index, criterion in enumerate(probes):
                criterion['command']['id'] = 'reopen_' + str(index)
                document['commands'].append(criterion['command'])
            (runtime / 'actions.json').write_text(json.dumps(document), encoding='utf8')
            maps = set()
            needs_world = any(c['command']['action'].startswith('level.') or
                              c['command']['action'] == 'gameplay.inspect_level' for c in probes)
            def add_world(value):
                if isinstance(value, str):
                    package = value.split(':', 1)[0].split('.', 1)[0]
                    if re.fullmatch(r'/Game/[A-Za-z0-9_/]+', package) and '..' not in package:
                        maps.add(package)
            for criterion in probes:
                arguments = criterion['command']['arguments']
                for key in ('world', 'actor_path'):
                    add_world(arguments.get(key))
                value = criterion.get('value')
                if criterion['command']['action'] == 'level.inspect' and isinstance(value, dict):
                    add_world(value.get('path'))
            if needs_world:
                targets = maps.copy()
                for entry in history:
                    if entry.get('document', {}).get('dry_run'):
                        continue
                    for command in entry.get('result', {}).get('commands', []):
                        if command.get('success') is not True or command.get('skipped'):
                            continue
                        data = command.get('data') or {}
                        if command.get('action') == 'level.open':
                            # Evidence before a successful switch describes the previous map.
                            maps = targets.copy()
                            add_world(data.get('world'))
                        if command.get('action') in ('gameplay.inspect_level', 'project.inspect_state'):
                            add_world(data.get('world'))
                        if command.get('action') == 'system.capabilities':
                            add_world(data.get('editor_world'))
            if len(maps) > 1:
                raise ValueError('Reopen criteria reference multiple maps')
            if needs_world and not maps:
                raise ValueError('Level persistence verification needs an inspected saved world path')
            script = executor
            if needs_world:
                # The Python commandlet can start in Untitled even with a map
                # argument. Load the snapshot explicitly before any assertions.
                script = runtime / 'verify_world.py'
                script.write_text(
                    "import runpy, unreal\n"
                    f"target = {next(iter(maps))!r}\n"
                    "levels = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)\n"
                    "if not levels.load_level(target):\n"
                    "    raise RuntimeError('Cannot load saved map ' + target)\n"
                    "world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()\n"
                    "if not world or world.get_path_name().split('.')[0] != target:\n"
                    "    raise RuntimeError('Wrong verification world for ' + target)\n"
                    f"runpy.run_path({str(executor)!r}, run_name='__main__')\n", encoding='utf8')
            args = [str(executable), str(clone / projects[0].name), '-run=pythonscript',
                    '-script=' + script.as_posix(), '-unattended', '-nop4', '-nosplash', '-NullRHI']
            done = subprocess.run(args, cwd=clone, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=timeout, check=False,
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            if done.returncode:
                raise ValueError(_process_error(clone, done.returncode))
            result = json.loads((runtime / 'result.json').read_text(encoding='utf-8-sig'))
            validate_response(result, document)
            if result.get('changed_objects') or any(c.get('changed_objects') for c in result.get('commands', [])):
                raise ValueError('Reopen verification unexpectedly changed project state')
            checks = evaluate_criteria(probes, [result] * len(probes))
            report.update(checks=checks, result=result, snapshot_sha256=hashlib.sha256(
                json.dumps(before, sort_keys=True).encode()).hexdigest(),
                success=bool(checks) and all(c['success'] for c in checks))
        if _inventory(root) != before:
            report.update(success=False, error='Persisted project changed during independent verification')
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        report.update(success=False, error=str(exc))
    return report

def verify_single_pass(project, task, history, verified, checks, assertions, **options):
    """Re-run read-back commands in a fresh process and evaluate their original expectations."""
    from .requirements import requests_save
    from .checks import evaluate_verification
    if not requests_save(task):
        return {'success': True, 'required': False}
    if not history or not verified.get('commands'):
        return {'success': False, 'required': True, 'error': 'No read-back evidence to reopen'}
    commands = [c for h in history for c in h.get('verification_document', {}).get('commands', [])]
    if not commands:
        return {'success': False, 'required': True, 'error': 'Missing verification document'}
    criteria = [{'id': 'reopen_' + str(i), 'description': 'Reopen ' + c['id'],
                 'command': dict(c, id='reopen_' + str(i)), 'path': '', 'operator': 'present'}
                for i, c in enumerate(commands)]
    from ..unreal.spatial.dimensions import dimension_probes, verify_dimensions
    from .goal_checks import goal_probes, verify_goal
    for extra in [*goal_probes(task), *dimension_probes(task, history=history)]:
        criteria.append(dict(extra, id='reopen_' + str(len(criteria))))
    report = verify_saved_state(project, criteria, history, **options)
    if report.get('success'):
        result = copy.deepcopy(report['result'])
        for command, original in zip(result.get('commands', []), commands):
            command['id'] = original['id']
        extra = verify_goal(task, [result], history) + verify_dimensions(task, [result], history=history)
        report['checks'].extend(extra)
        result['commands'] = result['commands'][:len(commands)]
        errors = evaluate_verification(result, checks) + [c['description'] for c in extra if not c['success']]
        from .assertions import evaluate_assertions
        assertions_result = evaluate_assertions(assertions, result)
        report['errors'] = errors + ['Reopened assertion failed' for a in assertions_result if not a['success']]
        report['success'] = not report['errors']
    report['required'] = True
    return report
