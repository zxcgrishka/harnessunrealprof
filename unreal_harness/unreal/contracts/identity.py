"""Native action identity, command outcomes and mutation replay."""
from .action_contract import is_mutating
from ...security import signature


def command_key(command):
    args = command.get('arguments', {})
    if command['action'] in {'blueprint.graph.inspect', 'graph.describe', 'blueprint.inspect',
                             'blueprint.widget.inspect', 'blueprint.state.inspect'} and isinstance(args, dict):
        # Both runtime handlers use only the Blueprint and the graph name.
        # A legacy edit policy can be present in recorded read arguments.
        args = dict(args)
        args.pop('conflict_mode', None)
        if command['action'] in {'blueprint.graph.inspect', 'graph.describe'}:
            args.setdefault('graph', 'EventGraph')
        path = args.get('blueprint')
        if isinstance(path, str) and path.startswith('/Game/') and ':' not in path:
            package, dot, name = path.partition('.')
            if dot and name == package.rsplit('/', 1)[-1]:
                args['blueprint'] = package
    if command['action'] == 'blueprint.compile' and isinstance(args, dict):
        target = _package_key(args.get('blueprint'))
        if target:
            args = {'save': False, **args, 'blueprint': target}
    return signature({'action': command['action'], 'arguments': args})


def _package_key(path):
    if isinstance(path, str) and path.startswith('/Game/'):
        return path.split(':', 1)[0].split('.', 1)[0].casefold()
    return None


def semantic_result(result):
    return {'success': result.get('success'), 'commands': [
        {k: c[k] for k in ('action', 'success', 'data', 'error_code', 'error', 'skipped') if k in c}
        for c in result.get('commands', [])]}


def completed_mutations(events):
    """Keep structural writes permanent and finalization scoped to the written packages."""
    requests, writes, saves, compiles = {}, set(), {}, {}
    for event in events:
        if event.get('kind') == 'unreal_request':
            doc = event['document']
            if not doc.get('dry_run'):
                requests[doc.get('run_id')] = doc['commands']
        elif event.get('kind') == 'unreal_response':
            commands = requests.pop(event.get('request_id'), [])
            result = event['result']
            if result.get('dry_run'):
                continue
            outcomes = {c['id']: c for c in result.get('commands', [])}
            for cmd in commands:
                reply = outcomes.get(cmd['id'], {})
                if not is_mutating(cmd) or reply.get('skipped'):
                    continue
                key = command_key(cmd)
                if result.get('execution_status') == 'unknown' or reply.get('success') is not True:
                    if (result.get('execution_status') == 'unknown' or reply.get('success') is not False
                            or reply.get('changed_objects')):
                        writes.add(key)
                    continue
                args = cmd.get('arguments', {})
                data = reply.get('data') if isinstance(reply.get('data'), dict) else {}
                targets = {_package_key(path) for path in reply.get('changed_objects', [])}
                if cmd['action'].startswith('blueprint.'):
                    targets.add(_package_key(data.get('blueprint') or args.get('blueprint')))
                targets.discard(None)
                if cmd['action'] in {'project.save', 'asset.save'}:
                    saves[key] = {_package_key(p) for field in ('assets', 'asset_paths', 'packages', 'package_paths')
                                  for p in args.get(field, []) if _package_key(p)}
                elif cmd['action'] == 'blueprint.compile':
                    compiles[key] = targets
                    saves = {k: paths for k, paths in saves.items() if paths and not targets.intersection(paths)}
                else:
                    writes.add(key)
                    if data.get('reused') and not data.get('updated'):
                        continue
                    compiles = {k: paths for k, paths in compiles.items() if not targets.intersection(paths)}
                    saves = {k: paths for k, paths in saves.items() if paths and not targets.intersection(paths)}
    # A missing reply never authorizes replay.
    return writes | set(saves) | set(compiles) | {
        command_key(c) for batch in requests.values() for c in batch if is_mutating(c)}
