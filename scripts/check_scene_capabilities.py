"""Verify native read/search/placement contracts without creating scene objects."""
import argparse
import json
import shutil
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unreal_harness.execution.transport import FileExecutionTransport


def replace(source, target):
    deadline = time.monotonic() + 2
    while True:
        try:
            source.replace(target)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def update_reloadable_runtime(project):
    folder = project / 'Content/Python'
    watcher = (folder / 'init_unreal.py').read_text(encoding='utf-8')
    if 'runpy.run_path(EXECUTOR_FILE' not in watcher:
        raise RuntimeError('Installed watcher does not load the executor per batch; close Editor and use the normal installer')
    backup = project / 'Saved/HarnessRuntimeBackups' / uuid.uuid4().hex
    backup.mkdir(parents=True)
    sources = {'execute_actions.py': ROOT / 'templates/unreal-project/Content/Python/execute_actions.py',
               'action_contract.py': ROOT / 'unreal_harness/unreal/contracts/action_contract.py',
               'actions-schema.md': ROOT / '.agents/skills/unreal-game-builder/references/actions-schema.md'}
    targets = {name: folder / name for name in sources}
    targets['actions-schema.md'] = project / '.agents/skills/unreal-game-builder/references/actions-schema.md'
    for name in sources:
        shutil.copy2(targets[name], backup / name)
    try:
        for name, source in sources.items():
            stage = targets[name].with_name(name + '.update-' + uuid.uuid4().hex)
            shutil.copyfile(source, stage)
            replace(stage, targets[name])
    except OSError:
        for name in sources:
            stage = targets[name].with_name(name + '.restore-' + uuid.uuid4().hex)
            shutil.copyfile(backup / name, stage)
            replace(stage, targets[name])
        raise
    return str(backup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--update-runtime', action='store_true')
    parser.add_argument('--output', type=Path, default=ROOT / 'Saved/HarnessReadiness/scene-native.json')
    args = parser.parse_args()
    project = args.project.resolve()
    transport = FileExecutionTransport(project, timeout=30)
    records = []
    with transport.session():
        # A correlated response clears only a genuinely completed pending request.
        records.append(transport.submit({'commands': [{'id': 'cap', 'action': 'system.capabilities', 'arguments': {}}]}))
        if not records[-1].get('success'):
            raise RuntimeError('Editor capability inspection failed')
        backup = update_reloadable_runtime(project) if args.update_runtime else None
        for action, arguments in [('system.describe_actions', {}), ('level.inspect', {'limit': 3}),
                                  ('asset.search', {'path': '/Engine', 'class': 'StaticMesh', 'recursive': True, 'limit': 3})]:
            records.append(transport.submit({'commands': [{'id': 'read', 'action': action, 'arguments': arguments}]}))
        assets = records[-1].get('commands', [{}])[0].get('data', {}).get('assets', [])
        if assets:
            source = assets[0]['path']
            records.append(transport.submit({'commands': [{'id': 'source', 'action': 'asset.inspect', 'arguments': {'asset': source}}]}))
            records.append(transport.submit({'dry_run': True, 'commands': [{'id': 'preview', 'action': 'level.spawn_actor',
                'arguments': {'asset': source, 'actor_label': 'HarnessPreviewOnly', 'transform': {'location': [0, 0, 0]}}}]}))
    success = bool(assets) and all(r.get('success') and not r.get('changed_objects') for r in records)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({'mode': 'C: native reads and dry-run only; no objects created', 'success': success,
        'runtime_backup': backup, 'results': records}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'success': success, 'source_matches': len(assets), 'runtime_backup': backup,
                      'report': str(args.output)}, ensure_ascii=False))
    return 0 if success else 1


if __name__ == '__main__':
    raise SystemExit(main())
