"""Host-owned persistence requirements derived from actual execution evidence.

Package existence and saving the latest in-memory state are separate checks.
These helpers never infer an asset identity from a proposed destination.
"""
import re

from ..unreal.contracts.action_contract import is_mutating
from ..policy import infer_read_only


_CREATES = {'asset.create', 'asset.duplicate', 'blueprint.create', 'blueprint.widget.create',
            'material.create', 'material_instance.create'}
_SAVING_CREATES = {'blueprint.create', 'blueprint.widget.create', 'material.create', 'material_instance.create'}
_SAVE = (r'\b(?:save|saving|persist|сохрани(?:те|ть)?|сохраня(?:й(?:те)?|ть)|'
         r'сохранени(?:е|я|ем))\b|\b(?:ensure|make\s+sure)\b[^.!?;]*\bsaved\b|'
         r'\b(?:должен|должна|должно|должны)\s+быть\s+сохран[её]н\w*\b')
_NEGATED_SAVE = re.compile(
    r"\b(?:do\s+not|don['’]t|never|not|without|no(?:\s+need\s+to)?)\s+"
    r'(?:(?:actually|explicitly|ever|to)\s+)*(?:save|saving|saved|persist)\b'
    r'|\b(?:не\s+(?:(?:надо|нужно|следует|требуется|ничего)\s+)*|без\s+)сохран\w*\b'
    r'|\b(?:save|saving|persistence)\s+(?:is\s+)?(?:not\s+(?:needed|required|necessary)|unnecessary)\b'
    r'|\b(?:сохранени\w*|сохранять|сохранить)\s+не\s+(?:нужно|требуется|надо|нуждается)\b', re.I)


def forbids_save(task):
    return bool(_NEGATED_SAVE.search(task))


def requests_save(task, *, read_only=None):
    if not isinstance(task, str) or (infer_read_only(task) if read_only is None else read_only):
        return False
    # Remove negated save requests rather than treating the word itself as intent.
    return bool(re.search(_SAVE, _NEGATED_SAVE.sub('', task), re.I))


def guard_writes(task, commands, history=()):
    """Bind edits to inspected actor identities and enforce negative save intent."""
    no_save = _NEGATED_SAVE.search(task)
    for command in commands:
        action = command['action']
        args = command.get('arguments', {})
        if no_save:
            implicit = (action in _SAVING_CREATES | {'blueprint.edit', 'blueprint.widget.edit',
                                                     'blueprint.state.configure', 'material_instance.set_parameters'}
                        or action == 'level.open' and 'template' in args)
            if (action in {'project.save', 'asset.save', 'object.call', 'backend.operation'} and is_mutating(command)
                    or args.get('save', implicit) is not False):
                raise ValueError('Task forbids persistence; omit save commands and explicitly set save=false')
        if action not in {'level.set_actor_transform', 'level.set_actor_property'}:
            continue
        bound = False
        field = 'label' if 'actor_label' in args else 'name'
        value = args.get('actor_' + field)
        for entry in reversed(history):
            if entry.get('phase', '').endswith('preflight') or entry.get('document', {}).get('dry_run'):
                continue
            reply = entry.get('result') or {}
            for item in reversed(reply.get('commands', [])):
                if item.get('action') != 'level.inspect' or not item.get('success') or item.get('skipped'):
                    continue
                actors = (item.get('data') or {}).get('actors', [])
                found = [a for a in actors if a.get(field) == value]
                if not found:
                    continue
                if len(found) != 1 or not found[0].get('path'):
                    raise ValueError('Actor identity is ambiguous; inspect the exact actor before editing')
                if item['data'].get('truncated'):
                    raise ValueError('Inspect the actor with an exact selector before editing')
                path = found[0]['path']
                bound = True
                for key, expected in [('actor_path', path), ('expected_world', path.split(':')[0])]:
                    if args.setdefault(key, expected) != expected:
                        raise ValueError('Actor identity differs from level.inspect')
                break
            else:
                continue
            break
        if not bound:
            raise ValueError('Actor edit requires a prior level.inspect with actor path and world')


def _package(path):
    if not isinstance(path, str) or not path.startswith('/Game/'):
        return None
    return path.split(':', 1)[0].split('.', 1)[0]


def _resolve(value, results):
    if isinstance(value, dict):
        if set(value) == {'$ref'}:
            current = results
            for part in value['$ref'].split('.'):
                current = current[int(part)] if isinstance(current, list) else current[part]
            return current
        return {key: _resolve(item, results) for key, item in value.items()}
    if isinstance(value, list):
        return [_resolve(item, results) for item in value]
    return value


def _executions(history):
    for entry in history:
        document, result = entry.get('document', {}), entry.get('result', {})
        if (not isinstance(document, dict) or not isinstance(result, dict)
                or 'preflight' in entry.get('phase', '') or document.get('dry_run')
                or result.get('dry_run') or result.get('execution_status') == 'unknown'):
            continue
        results = {r['id']: r for r in result.get('commands', [])
                   if isinstance(r, dict) and 'id' in r}
        for command in document.get('commands', []):
            response = results.get(command.get('id'), {})
            if not response or response.get('skipped'):
                continue
            try:
                args = _resolve(command.get('arguments', {}), results)
            except (KeyError, TypeError, IndexError, ValueError):
                args = {}  # Unresolved targets cannot supply save evidence.
            data = response.get('data', {})
            yield command, args, data if isinstance(data, dict) else {}, response


def pending_blueprint_compiles(criteria, history, *, proposed=()):
    """Return edited targets needing compilation, optionally forecasting a successful batch.

    Proposals are for cost estimation only. Finalization always uses recorded outcomes.
    """
    expected = {}
    for criterion in criteria:
        command = criterion['command']
        if command['action'] not in {'blueprint.inspect', 'blueprint.widget.inspect', 'blueprint.state.inspect'} or criterion.get('operator') != 'equals':
            continue
        value = criterion.get('value')
        path = criterion.get('path')
        status = value.get('compile_status') if not path and isinstance(value, dict) else (
            value if path == 'compile_status' else None)
        target = command['arguments'].get('blueprint')
        package = _package(target)
        if package and status == 'BS_UP_TO_DATE':
            expected[package.casefold()] = target
    pending = {}
    for command, args, data, reply in _executions(history):
        action = command['action']
        if not action.startswith('blueprint.') or not is_mutating(command):
            continue
        package = (_package(args.get('blueprint')) or '').casefold()
        if package not in expected:
            continue
        if not reply.get('success') or action == 'blueprint.compile':
            pending.pop(package, None)
        elif action.startswith('blueprint.graph.') or action in {'blueprint.edit', 'blueprint.widget.edit', 'blueprint.state.configure'}:
            auto_saved = {(_package(p) or '').casefold() for p in reply.get('auto_saved_packages', [])}
            if data.get('compiled') and (data.get('saved') or package in auto_saved):
                pending.pop(package, None)
            else:
                pending[package] = expected[package]
    for command in proposed:
        action, args = command['action'], command.get('arguments', {})
        if not action.startswith('blueprint.') or not is_mutating(command):
            continue
        target = args.get('blueprint')
        package = (_package(target) or '').casefold()
        if isinstance(target, dict) and '$ref' in target:
            if action != 'blueprint.compile':
                pending.update(expected)
        elif package in expected:
            if action == 'blueprint.compile' or (action == 'blueprint.edit'
                    and args.get('compile', True) and args.get('save', True)):
                pending.pop(package, None)
            elif action.startswith('blueprint.graph.') or action == 'blueprint.edit':
                pending[package] = expected[package]
    return list(pending.values())


def new_blueprint_save_checks(commands, existing_probes):
    """Count newly touched packages once, including edits to pre-existing graphs."""
    known = {_package(p['command']['arguments'].get('asset')) for p in existing_probes
             if p['command']['action'] == 'asset.inspect'}
    targets = {_package(c.get('arguments', {}).get('blueprint')) for c in commands
               if c['action'].startswith('blueprint.') and is_mutating(c)}
    return len(targets - known - {None})


def _state(task, history, read_only=None):
    """Return insertion-ordered package -> {path, saved} for created assets."""
    if not requests_save(task, read_only=read_only):
        return {}
    assets = {}
    current_world = None
    for command, args, data, response in _executions(history):
        action, success = command.get('action'), response.get('success') is True
        world = data.get('world') or data.get('editor_world')
        actor = data.get('actor_path') or data.get('path')
        if not world and isinstance(actor, str) and ':' in actor:
            world = actor
        if success and isinstance(world, str):
            current_world = _package(world)
        auto_saved = {_package(path) for path in response.get('auto_saved_packages', [])
                      if isinstance(path, str)} if success and isinstance(response.get('auto_saved_packages', []), list) else set()
        auto_saved.discard(None)
        # Native auto-save confirmations apply to packages by identity and only
        # after this command succeeded. A later write resets that state below.
        for package in auto_saved:
            if package in assets:
                assets[package]['saved'] = True
            if '@level:' + package in assets:
                assets['@level:' + package]['saved'] = True
        if action in _CREATES and success and data.get('created') is not False and not data.get('reused'):
            path = data.get('asset_path') or data.get('path')
            package = _package(path)
            if package:
                assets[package] = {'path': path, 'saved': package in auto_saved or (action in _SAVING_CREATES
                                   and args.get('save', True) and data.get('saved') is not False)}
            continue
        if action in _CREATES and success and (data.get('reused') or data.get('created') is False) and not data.get('updated'):
            continue  # Reusing an existing asset performs no new write.
        if action in {'asset.save', 'project.save'}:
            if not success:
                continue
            if action == 'project.save':
                if args.get('save_assets') and data.get('assets_saved') is True:
                    for path in data.get('asset_paths', []):
                        if _package(path) in assets:
                            assets[_package(path)]['saved'] = True
                if args.get('save_level', not args.get('save_assets')) and data.get('level_saved') is True:
                    key = '@level:' + current_world if current_world else '@level'
                    if key in assets:
                        assets[key]['saved'] = True
            else:
                # The native handler returns identities actually saved. Arguments
                # alone cannot prove a particular requested package was saved.
                saved = [path for field in ('assets_saved', 'packages_saved')
                         for path in (data[field] if isinstance(data.get(field), list) else [])]
                for path in saved:
                    if _package(path) in assets:
                        assets[_package(path)]['saved'] = True
                    key = '@level:' + (_package(path) or '')
                    if key in assets:
                        assets[key]['saved'] = True
            continue
        if not is_mutating(command) or action in {"content.create_folder", "gameplay.verify_startup"}:
            continue
        if action == 'level.open':
            # Opening an existing map changes no package. Template creation
            # saves the map natively. Verify that package independently below.
            if success and data.get('created') and _package(data.get('world')):
                assets[_package(data['world'])] = {'path': data['world'], 'saved': True}
            continue
        if action.startswith('level.') or action == 'gameplay.set_mode':
            if not data.get('reused') or data.get('updated'):
                key = '@level:' + current_world if current_world else '@level'
                assets[key] = {'path': current_world or 'current level', 'saved': success and current_world in auto_saved}
            generated = data.get('generated_material')
            if 'color' in data and not _package(generated):
                assets['@material'] = {'path': 'unidentified generated material', 'saved': False}
            if _package(generated):
                assets[_package(generated)] = {'path': generated, 'saved': success and (
                    _package(generated) in auto_saved or data.get('material_saved') is True)}
            continue
        targets = [args.get(key) for key in ('asset', 'object', 'blueprint', 'material', 'material_instance')]
        targets += [data.get(key) for key in ('asset_path', 'path', 'blueprint', 'material_instance')]
        targets += response.get('changed_objects', [])
        for target in targets:
            package = _package(target)
            if not package or (package not in assets and not success and not response.get('changed_objects')):
                continue
            assets.setdefault(package, {'path': target, 'saved': False})
            # Failed commands can leave partial changes, but cannot prove a save.
            saved = success and (data.get('saved') is True or (
                'saved' not in data and action in {'blueprint.edit', 'blueprint.compile'}
                and args.get('save') is True))
            if success and action in {'material_instance.set_parameters', 'material.create'}:
                saved = args.get('save', True) and data.get('saved') is not False
            assets[package]['saved'] = saved or package in auto_saved
    return assets


def persistence_probes(task, history, *, read_only=None):
    """Build acceptance criteria for an explicit RU/EN request to save creations."""
    return [
        {'id': f'host_persistence_{index}', 'description': 'Changed asset package exists on disk: ' + asset['path'],
         'command': {'id': f'host_persistence_probe_{index}', 'action': 'asset.inspect',
                     'arguments': {'asset': asset['path']}},
         'path': 'exists_on_disk', 'operator': 'equals', 'value': True}
        for index, (package, asset) in enumerate(_state(task, history, read_only).items()) if not package.startswith('@')
    ]


def persistence_errors(task, history, *, read_only=None):
    """Explain missing native save evidence for each creation's latest state."""
    return ['Explicit save request lacks successful save evidence after the latest change: ' + asset['path']
            for asset in _state(task, history, read_only).values() if not asset['saved']]


def acceptance_snapshot(history):
    """Keep archived checks separate from checks of the latest executed state."""
    index = next((i for i in range(len(history) - 1, -1, -1)
                  if history[i].get('phase') == 'acceptance'), None)
    if index is None:
        return [], False
    checks = history[index].get('checks', [])
    stale = False
    for entry in history[index + 1:]:
        document = entry.get('document') or {}
        result = entry.get('result')
        if not isinstance(result, dict):
            result = {}
        if ('preflight' in entry.get('phase', '') or document.get('dry_run') or result.get('dry_run')):
            continue
        responses = {r.get('id'): r for r in result.get('commands', [])}
        if any(is_mutating(c) and not responses.get(c.get('id'), {}).get('skipped')
               for c in document.get('commands', [])):
            stale = True
            break
    return checks, stale
