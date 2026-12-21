"""Isolated disk experiments with verified project snapshots."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import uuid

META = '.harness-experiment'
EXCLUDED = {META, '.git', 'Saved', 'Intermediate', 'DerivedDataCache'}


def _plain(path):
    path = Path(path).absolute()
    for candidate in (path, *path.parents):
        if candidate.is_symlink() or (candidate.exists() and bool(getattr(candidate.lstat(), 'st_file_attributes', 0) & 1024)):
            raise ValueError('Linked paths are not supported: ' + str(candidate))
    return path.resolve()


def _project(path):
    path = _plain(path)
    files = list(path.glob('*.uproject')) if path.is_dir() else [path]
    if len(files) != 1 or files[0].suffix != '.uproject' or not files[0].is_file():
        raise ValueError('Expected exactly one Unreal project')
    return _plain(files[0])


def _closed(project):
    """Fail closed when process enumeration is unavailable."""
    if os.name == 'nt':
        command = ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                   '$ErrorActionPreference="Stop"; @(Get-CimInstance Win32_Process -Filter "Name LIKE \'UnrealEditor%\'" | Select-Object -ExpandProperty CommandLine) | ConvertTo-Json -Compress']
        command[-1] = '[Console]::OutputEncoding=[Text.Encoding]::UTF8; ' + command[-1]
        try:
            output = subprocess.run(command, capture_output=True, encoding='utf-8-sig', timeout=20, check=True,
                                    creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()
        except subprocess.SubprocessError as exc:
            raise ValueError('Cannot establish editor state') from exc
        rows = json.loads(output) if output else []
        rows = [rows] if isinstance(rows, str) else rows
        if any(not isinstance(row, str) for row in rows):
            raise ValueError('Cannot establish editor state')
    elif Path('/proc').is_dir():
        rows = []
        for entry in Path('/proc').iterdir():
            if entry.name.isdecimal():
                try:
                    rows.append((entry / 'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace'))
                except FileNotFoundError:
                    continue
    else:
        raise ValueError('Editor process detection is unavailable on this platform')
    needle = str(project).replace('\\', '/').casefold()
    if any('unrealeditor' in row.casefold() and needle in row.replace('\\', '/').casefold() for row in rows):
        raise ValueError('Close the editor for project ' + str(project))


def _files(root, *, directories=False):
    root = _plain(root)
    files = {}
    def failed(exc):
        raise exc
    for current, dirs, names in os.walk(root, followlinks=False, onerror=failed):
        current = Path(current)
        for name in list(dirs):
            path = current / name
            _plain(path)
            if current == root and name in EXCLUDED:
                dirs.remove(name)
            elif directories:
                files[path.relative_to(root).as_posix() + '/'] = None
        for name in names:
            path = _plain(current / name)
            if not path.is_file() or path.stat().st_nlink != 1:
                raise ValueError('Unsupported file ' + str(path))
            digest = hashlib.sha256()
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
            files[path.relative_to(root).as_posix()] = digest.hexdigest()
    return files


def _write(path, value):
    temporary = path.with_suffix('.' + uuid.uuid4().hex + '.tmp')
    with temporary.open('x', encoding='utf8') as stream:
        json.dump(value, stream, indent=2)
    temporary.replace(path)


def _load(workspace):
    root = _plain(workspace)
    manifest_path = _plain(root / META / 'manifest.json')
    manifest = json.loads(manifest_path.read_text(encoding='utf8'))
    if manifest.get('version') != 1 or manifest.get('workspace') != str(root):
        raise ValueError('Workspace identity does not match manifest')
    source = _plain(manifest['source'])
    if root == source or root in source.parents or source in root.parents:
        raise ValueError('Source and experiment must be disjoint')
    project = _plain(root / manifest['project'])
    if project.parent != root or project.suffix != '.uproject':
        raise ValueError('Invalid project identity')
    _closed(project)
    return root, manifest


def _copy_tree(source, root, entries):
    for name in entries:
        dest = root / name
        if name.endswith('/'):
            dest.mkdir(parents=True, exist_ok=True)
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / name, dest)


def create(project, workspace):
    project, root = _project(project), _plain(workspace)
    source = project.parent
    if root.exists() or root == source or root in source.parents or source in root.parents:
        raise ValueError('Choose a new workspace outside the source tree')
    _closed(project)
    before = _files(source, directories=True)
    root.mkdir(parents=True)
    _copy_tree(source, root, before)
    if _files(root, directories=True) != before or _files(source, directories=True) != before:
        raise ValueError('Project changed while copying; experiment is incomplete')
    (root / META).mkdir()
    hashes = {k: v for k, v in before.items() if v is not None}
    _write(root / META / 'manifest.json', dict(version=1, workspace=str(root), source=str(source),
           project=project.name, source_hashes=hashes))
    checkpoint(root, 'initial')
    return dict(workspace=str(root), project=str(root / project.name), files=len(hashes))


def _snapshot(root, name):
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', name):
        raise ValueError('Invalid checkpoint name')
    target = _plain(root / META / 'checkpoints' / name)
    if os.name == 'nt' and not str(target).startswith('\\\\?\\'):
        # A snapshot prefix can push a valid source path past legacy MAX_PATH.
        text = str(target)
        target = Path('\\\\?\\UNC\\' + text[2:] if text.startswith('\\\\') else '\\\\?\\' + text)
    return target


def checkpoint(workspace, name):
    root, _ = _load(workspace)
    target = _snapshot(root, name)
    if target.exists():
        raise ValueError('Checkpoint already exists')
    hashes = _files(root, directories=True)
    target.mkdir(parents=True)
    _copy_tree(root, target / 'files', hashes)
    if _files(target / 'files', directories=True) != hashes or _files(root, directories=True) != hashes:
        raise ValueError('Snapshot changed while copying')
    _write(target / 'snapshot.json', dict(files=hashes, directories=True))
    return dict(checkpoint=name, files=sum(v is not None for v in hashes.values()))


def diff(workspace, name='initial'):
    root, _ = _load(workspace)
    snapshot = _snapshot(root, name)
    metadata = json.loads(_plain(snapshot / 'snapshot.json').read_text(encoding='utf8'))
    before = metadata['files']
    directories = metadata.get('directories') is True
    if _files(snapshot / 'files', directories=directories) != before:
        raise ValueError('Checkpoint integrity verification failed')
    after = _files(root, directories=directories)
    return dict(added=sorted(after.keys() - before.keys()), removed=sorted(before.keys() - after.keys()),
                modified=sorted(p for p in before.keys() & after.keys() if before[p] != after[p]))


def restore(workspace, name):
    root, _ = _load(workspace)
    changes = diff(root, name)
    snapshot = _snapshot(root, name)
    metadata = json.loads(_plain(snapshot / 'snapshot.json').read_text(encoding='utf8'))
    expected = metadata['files']
    # Keep a complete rescue checkpoint before touching the experimental files.
    rescue = 'before_restore_' + uuid.uuid4().hex
    checkpoint(root, rescue)
    _closed(root / json.loads((root / META / 'manifest.json').read_text(encoding='utf8'))['project'])
    if diff(root, rescue) != dict(added=[], removed=[], modified=[]) or diff(root, name) != changes:
        raise ValueError('Experiment changed during restore preparation')
    # Descendants sort after their parent. Never remove a non-empty directory.
    for relative in reversed(changes['added']):
        path = _plain(root / relative)
        if relative.endswith('/'):
            path.rmdir()
        else:
            path.unlink()
    for relative in changes['removed'] + changes['modified']:
        path = _plain(root / relative)
        if relative.endswith('/'):
            path.mkdir(parents=True, exist_ok=True)
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name('.restore-' + uuid.uuid4().hex)
        shutil.copy2(snapshot / 'files' / relative, temporary)
        temporary.replace(path)
    if _files(root, directories=metadata.get('directories') is True) != expected:
        raise ValueError('Restore incomplete; rescue checkpoint ' + rescue)
    return dict(restored=name, rescue=rescue, changes=changes)


def register(subparsers):
    parser = subparsers.add_parser('experiment', help='Create isolated Unreal experiments and restore checkpoints')
    commands = parser.add_subparsers(dest='experiment_command', required=True)
    new = commands.add_parser('create')
    new.add_argument('--project', required=True)
    new.add_argument('--workspace', required=True)
    for action in ('checkpoint', 'diff', 'restore'):
        command = commands.add_parser(action)
        command.add_argument('--workspace', required=True)
        command.add_argument('name', nargs='?' if action == 'diff' else None, default='initial')


def dispatch(args):
    action = args.experiment_command
    result = create(args.project, args.workspace) if action == 'create' else globals()[action](args.workspace, args.name)
    print(json.dumps(result, ensure_ascii=False))
    return 0
