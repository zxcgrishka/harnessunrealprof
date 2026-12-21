"""Replay editor evidence into a project projection with explicit freshness."""
import copy

from .contracts.action_contract import is_mutating
from ..unreal.contracts.identity import command_key
from ..security import signature


def targets(value):
    result = set()
    if isinstance(value, str) and value.startswith('/Game/'):
        result.add(value.split(':', 1)[0].split('.', 1)[0])
    elif isinstance(value, dict):
        for nested in value.values():
            result.update(targets(nested))
    elif isinstance(value, list):
        for nested in value:
            result.update(targets(nested))
    return result


def project_state(history, attempt_start=0):
    """Historical evidence guides implementation. Fresh observations still need acceptance."""
    observations = {}
    epoch = 0
    edit_epoch = 0
    for index, entry in enumerate(history):
        if entry.get('phase') in {'acceptance', 'deferred_verification'}:
            batches = [([probe], result) for probe, result in zip(entry.get('probes', []), entry.get('results', []))]
        else:
            doc = entry.get('document', {})
            if doc.get('dry_run') or 'preflight' in entry.get('phase', ''):
                continue
            batches = [(doc.get('commands', []), entry.get('result', {}))]
        for commands, result in batches:
            if not isinstance(result, dict) or result.get('dry_run'):
                continue
            replies = {r.get('id'): r for r in result.get('commands', []) if isinstance(r, dict)}
            for command in commands:
                if is_mutating(command):
                    epoch += 1
                    if command['action'] != 'gameplay.verify_startup':
                        edit_epoch += 1
                    reply = replies.get(command.get('id'), {})
                    changed = targets(reply.get('changed_objects', []))
                    if not changed and len(commands) == 1:
                        changed = targets(result.get('changed_objects', []))
                    local = (reply.get('success') is True and changed
                             and command['action'].startswith(('blueprint.', 'material.', 'asset.'))
                             and command['action'] != 'gameplay.verify_startup')
                    affected = set(changed)
                    if local:
                        grew = True
                        while grew:
                            before = len(affected)
                            for old in observations.values():
                                if affected.intersection(old['references']):
                                    affected.update(old['targets'])
                            grew = len(affected) != before
                    for old in observations.values():
                        if (not local or not old['targets'] or affected.intersection(old['targets'])
                                or old['action'] in {'asset.search', 'content.list', 'level.inspect', 'gameplay.inspect_level'}):
                            old['invalidated'] = True
                    continue
                key = command_key(command)
                reply = replies.get(command.get('id'), {})
                good = (result.get('success') is True and reply.get('success') is True and not reply.get('skipped')
                        and reply.get('action', command['action']) == command['action']
                        and isinstance(reply.get('data'), dict))
                observations[key] = dict(key=key, action=command['action'], command=copy.deepcopy(command),
                                         data=reply['data'] if good else {},
                                         references=sorted(targets(reply['data'])) if good else [],
                                         success=good, epoch=epoch, invalidated=False, history_index=index,
                                         fresh=index >= attempt_start,
                                         targets=sorted(targets(command.get('arguments', {}))))
    assets, dependencies = {}, set()
    for item in observations.values():
        item['current'] = bool(item['success'] and not item['invalidated'] and item['fresh'])
        for path in item['targets']:
            asset = assets.setdefault(path, dict(observations=[], current=False))
            asset['observations'].append(item['key'])
            asset['current'] |= item['current']
            if item['success']:
                dependencies.update((path, dependency) for dependency in item['references'] if dependency != path)
    revision = signature([epoch, [(o['key'], o['epoch'], o['history_index'], o['current'], signature(o['data']))
                                  for o in observations.values()]])
    return dict(version=1, revision=revision, epoch=epoch, edit_epoch=edit_epoch, observations=list(observations.values()),
                conflicts=conflicts(observations.values()),
                assets=assets, dependencies=[dict(source=a, target=b) for a, b in sorted(dependencies)],
                notice='Projection of editor observations. Current means fresh after the last mutation, not accepted.')


def conflicts(observations):
    """Compare only fresh observations of the same identity and property."""
    facts = {}
    for row in observations:
        if not row['current']:
            continue
        data = row['data']
        if row['action'] == 'level.inspect':
            objects = [(a.get('path'), a) for a in data.get('actors', []) if isinstance(a, dict)]
        elif row['action'] == 'object.inspect':
            objects = [(data.get('object'), data.get('properties') or {})]
        else:
            continue
        for path, obj in objects:
            if not isinstance(path, str) or not path or not isinstance(obj, dict):
                continue
            for name in ('hidden', 'bHidden'):
                if type(obj.get(name)) is bool:
                    facts.setdefault((path, 'hidden'), {})[row['action']] = obj[name]
    return [dict(path=p, field=f, observations=values) for (p, f), values in facts.items()
            if len(set(values.values())) > 1][:8]


def _facts(data):
    facts = {key: data[key] for key in ('exists', 'saved', 'compile_status', 'graph', 'world', 'class')
             if key in data and isinstance(data[key], (bool, str)) and len(str(data[key])) <= 160}
    for field in ('components', 'variables', 'nodes', 'connections'):
        values = data.get(field)
        if isinstance(values, list):
            facts[field + '_count'] = len(values)
            names = [v.get('name') or v.get('function_name') or v.get('title') if isinstance(v, dict) else v
                     for v in values[:5]]
            if any(isinstance(v, str) for v in names):
                facts[field + '_sample'] = [v[:72] for v in names if isinstance(v, str)]
    return facts


def summary(state, targets=()):
    """Bound the model-facing view without copying graph pins or full property dumps."""
    selected = set(targets)
    observations = sorted((o for o in state['observations'] if not selected or selected.intersection(o['targets'])),
                          key=lambda o: o['history_index'])[-32:]
    rows = [{k: o[k] for k in ('key', 'action', 'targets', 'current', 'fresh', 'history_index', 'success')}
            for o in observations]
    for row, item in zip(rows[-6:], observations[-6:]):
        if item['current']:
            row['facts'] = _facts(item['data'])
    return dict(revision=state['revision'], epoch=state['epoch'],
                observations=rows,
                dependencies=[d for d in state['dependencies'] if not selected or d['source'] in selected][:64],
                notice=state['notice'])
