"""Shared event-derived control state and capability resolution, not an executor."""
import copy
import hashlib
import json
import re

from .action_contract import ACTION_METADATA, ACTION_SCHEMAS, describe_contract, is_mutating, validate_document
from .policy import read_catalog
from .observability import IDENTIFIERS


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':'), allow_nan=True).encode('utf-8')).hexdigest()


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


def registry_check():
    errors = []
    for name, meta in ACTION_METADATA.items():
        if any(required not in ACTION_METADATA for required in meta.get('discovery', [])):
            errors.append(name + ': unknown discovery dependency')
        if any(ACTION_METADATA[required]['mutates'] for required in meta.get('discovery', []) if required in ACTION_METADATA):
            errors.append(name + ': discovery must be read-only')
        for probe in meta.get('verification_actions') or []:
            if probe not in ACTION_METADATA or (ACTION_METADATA[probe]['mutates'] and probe != 'gameplay.verify_startup'):
                errors.append(name + ': invalid verification action ' + probe)
        if meta['arguments_schema'] != ACTION_SCHEMAS[name]:
            errors.append(name + ': argument schema differs')
        if not meta.get('description') or not meta.get('usage'):
            errors.append(name + ': metadata incomplete')
        usage = meta.get('usage', {})
        if any(key not in usage for key in ('required_arguments', 'permissions', 'success', 'errors', 'limits', 'prerequisites', 'side_effects')):
            errors.append(name + ': usage contract incomplete')
        try:
            validate_document({'commands': [meta['example']]})
            for probe in meta.get('discovery_probes', []):
                command = dict(probe, id='discovery_probe')
                validate_document({'commands': [command]})
                if is_mutating(command):
                    errors.append(name + ': discovery probe must not mutate')
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(name + ': example invalid: ' + str(exc))
    return errors


def capability_view(catalog, phase='action', read_only=False, selected=(), compact=False):
    registered = [m['name'] for m in describe_contract()]
    permitted = read_catalog(catalog) if read_only or phase in {'research', 'reconcile'} else catalog
    result = {'registered': registered, 'runtime_available': [m['name'] for m in catalog],
            'policy_allowed': [m['name'] for m in permitted], 'selected': sorted(selected),
            'phase': phase, 'read_only': read_only,
            'notice': 'Selection is a context subset, not backend support. Research/reconcile restrict execution temporarily. Obtain contracts from the runtime catalog; unsupported requires an actual capability limitation.'}
    if compact:
        result['registered_count'] = len(result.pop('registered'))
        result.pop('notice')
    return result


def preferred_actions(catalog, task):
    """Find direct operations for a requested outcome within the supplied catalog.

    This only selects contracts. Argument generation, prerequisites and write
    permission remain the responsibility of the regular planning/execution path.
    """
    available = {m['name'] for m in catalog}
    text = task.casefold()
    explicit = [name for name in sorted(available) if name in text]
    # Explicit native names outrank inferred alternatives. A named backend or
    # reflection call is also intentional, so leave that selection intact.
    if explicit:
        return explicit
    creates = re.search(r'\b(?:creat\w*|build\w*|construct\w*|spawn\w*|place\w*|add\w*|'
                        r'созда\w*|постро\w*|размест\w*|расстав\w*|добав\w*|собер\w*)\b', text)
    candidates = []
    if creates:
        geometry = re.search(r'\b(?:cubes?|spheres?|cylinders?|cones?|planes?|primitives?|'
                             r'roads?|tracks?|guardrails?|barriers?|platforms?|columns?|stairs?|'
                             r'куб\w*|сфер\w*|цилиндр\w*|конус\w*|плоскост\w*|примитив\w*|'
                             r'трасс\w*|дорож\w*|огражден\w*|барьер\w*|платформ\w*|колонн\w*|лестниц\w*)\b', text)
        # A specific mesh/Blueprint or spline describes its own construction
        # mechanism. Do not silently substitute primitive geometry for it.
        specified_asset = re.search(r'\b(?:blueprint|spline|landscape|skeletal|static\s*mesh|'
                                    r'сплайн\w*|ландшафт\w*|блюпринт\w*)\b', text)
        if geometry and not specified_asset:
            candidates.append('level.create_primitive')
        if re.search(r'\b(?:folders?|directories|папк\w*|каталог\w*)\b', text):
            candidates.append('content.create_folder')
        if re.search(r'\b(?:materials?|материал\w*)\b', text) and not geometry:
            candidates.append('material.create')
    return [name for name in candidates if name in available]


# Operations normally used together after reading the same target. Treat the
# group as a routing preference, never as an executable recipe.
AUTHORING_GROUPS = {
    'blueprint.graph.inspect': ('blueprint.graph.add_node', 'blueprint.graph.connect',
                                'blueprint.graph.set_pin_value'),
}


def authoring_contracts(catalog, reads, plan=None):
    """Resolve edits from actual inspection contracts, even for behavioral criteria.

    A Play predicate may never mention the asset or graph used to implement it.
    Look for operations that both consume and verify against the observed data.
    Return names only. The runtime catalog and milestone still bound the choice.
    """
    available = {m['name']: m for m in catalog}
    allowed = set(available)
    if plan:
        active = next((item for item in plan['items'] if item['status'] != 'verified'), None)
        allowed = set(active['writes']) if active else set()
    result = []
    for read in dict.fromkeys(reads):
        if read not in available:
            continue
        matching = [m for m in catalog if m['mutates'] and m['name'] in allowed
                    and read in (m.get('discovery') or []) and read in (m.get('verification_actions') or [])]
        # Node creation and pin wiring form one editing operation across steps.
        # Keep their schemas together even when the acceptance test is in Play.
        priority = AUTHORING_GROUPS.get(read, ())
        matching.sort(key=lambda m: (m.get('workflow') != available[read].get('workflow'),
                                     priority.index(m['name']) if m['name'] in priority else len(priority),
                                     m['name']))
        result.extend(m['name'] for m in matching[:3])
    return list(dict.fromkeys(result))


def resolve_selection(catalog, selected, *, task='', criteria=(), known=(), requested=(), read_only=False, limit=6):
    """Expand a router subset from canonical metadata; never grant permissions."""
    by_name = {m['name']: m for m in catalog}
    preferred = preferred_actions(read_catalog(catalog) if read_only else catalog, task)
    direct_dependencies = [name for action in preferred for name in ACTION_METADATA.get(action, {}).get('discovery', [])
                           if name in by_name]
    chosen = list(preferred) + direct_dependencies + [name for name in known if name in by_name]
    roots = [ACTION_METADATA[name] for name in sorted(set(selected) | set(known) | set(preferred)) if name in ACTION_METADATA]
    # Resolve prerequisites BEFORE filtering by phase: selected mutations may be
    # temporarily absent from catalog but their permitted inspections must remain.
    dependencies = []
    for index in range(max((len(m.get('discovery', [])) for m in roots), default=0)):
        for meta in roots:
            if len(meta.get('discovery', [])) > index:
                name = meta['discovery'][index]
                if name in by_name and name not in dependencies:
                    dependencies.append(name)
    if read_only:
        chosen = dependencies + chosen
    required = [c.get('command', {}).get('action') for c in criteria]
    chosen.extend(name for name in required if name in by_name and name not in chosen)
    chosen.extend(name for name in sorted(selected) if name in by_name and name not in chosen)
    if not read_only:
        chosen.extend(name for name in dependencies if name not in chosen)
    terms = set(re.findall(r'[^\W_]+', task.casefold()))
    def rank(meta):
        words = set(re.findall(r'[^\W_]+', (meta['name'] + ' ' + meta['description']).casefold()))
        return (-len(terms & words), meta['name'])
    ranked = sorted(catalog, key=rank)
    # Empty/incomplete routing is not proof of unsupported. Keep a path to
    # permitted mutation even when the router chose only inspection tools.
    if not read_only and not any(by_name[n]['mutates'] for n in chosen):
        candidate = next((m for m in ranked if m['mutates']), None)
        if candidate:
            chosen.insert(0, candidate['name'])
    if not chosen:
        chosen = [m['name'] for m in ranked[:limit]]
    ordered = [by_name[name] for name in dict.fromkeys(chosen)]
    if not read_only and limit >= 3:
        # A mutation window must retain the contracts needed to inspect its
        # target. Otherwise a cached router choice can permanently exclude the
        # very reads needed to finish or repair the selected operation.
        writes = [m for m in ordered if m['mutates']]
        required_names = list(dict.fromkeys(required))
        required = set(required_names)
        def dependency_rank(meta):
            discovered = ACTION_METADATA.get(meta['name'], {}).get('discovery', [])
            return (meta['name'] not in preferred, -len(required.intersection(discovered)),
                    -meta['name'].count('.'), -len(discovered), chosen.index(meta['name']))
        primary = min(writes, key=dependency_rank) if writes else None
        if primary:
            deps = ACTION_METADATA.get(primary['name'], {}).get('discovery', [])
            namespaces = primary['name'].split('.')[:-1]
            prefixes = ['.'.join(namespaces) + '.', namespaces[-1] + '.']
            deps = sorted((n for n in deps if n in by_name),
                          key=lambda n: (not any(n.startswith(p) for p in prefixes),
                                         n not in required, deps.index(n)))
            requested_reads = [n for n in (*preferred, *known) if n in by_name and not by_name[n]['mutates']]
            reads = list(dict.fromkeys(requested_reads[:1] + [
                n for n in required_names if n in by_name and not by_name[n]['mutates']] + deps))
            # Keep two authoring choices when possible. Dependencies occupy the
            # remaining slots, and incidental router choices can be recalled.
            if reads:
                reads = reads[:max(1, limit - min(2, len(writes)))]
                remaining = [m for m in writes if m is not primary]
                if any(c.get('command', {}).get('action') == 'blueprint.graph.inspect'
                       and c.get('path') == 'connections' and c.get('operator') == 'contains' for c in criteria):
                    remaining.sort(key=lambda m: (m['name'] not in preferred, m['name'] not in known,
                                                  m['name'] != 'blueprint.graph.connect'))
                roots = [primary] + remaining[:1]
                promoted = roots + [by_name[n] for n in reads]
                promoted_names = {m['name'] for m in promoted}
                ordered = promoted + [m for m in ordered if m['name'] not in promoted_names]
    # Explicit, current help has priority over inferred tools and historical
    # contracts. Load the live schemas, never schemas from the help response.
    pinned = [name for name in dict.fromkeys(requested) if name in by_name
              and (not read_only or not by_name[name]['mutates'])]
    if pinned:
        dependencies = list(dict.fromkeys(name for root in pinned
                            for name in ACTION_METADATA.get(root, {}).get('discovery', [])
                            if name in by_name and name not in pinned and not by_name[name]['mutates']))
        workflows = {by_name[name].get('workflow') for name in pinned}
        dependencies.sort(key=lambda name: by_name[name].get('workflow') not in workflows)
        promoted = pinned + dependencies
        ordered = [by_name[name] for name in promoted] + [m for m in ordered if m['name'] not in promoted]
    bounded = ordered[:limit]
    if not read_only and not any(m['mutates'] for m in bounded):
        write = next((m for m in ordered if m['mutates'] and m['name'] in selected),
                     next((m for m in ordered if m['mutates']), None))
        if write and len(pinned) < limit:
            bounded = bounded[:len(pinned)] + [write] + bounded[len(pinned):limit - 1]
    return bounded


def derive_state(task, events, criteria=(), phase=None):
    """Projection only: checkpoints/events remain authoritative on resume."""
    requests, operations, changes, help_cache, reads, strategies = {}, [], set(), {}, {}, []
    available, capabilities, last_error, selected, backends = [], {}, None, [], {}
    epoch, model_calls, command_count, recoveries = 0, 0, 0, 0
    identifiers = set()
    def collect_identifiers(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in IDENTIFIERS and isinstance(item, str) and not any(tag in item for tag in ('HLOD0_Instancing', 'LandscapeStreamingProxy', '_UAID_')):
                    identifiers.add(item)
                collect_identifiers(item)
        elif isinstance(value, list):
            for item in value:
                collect_identifiers(item)
    checks, requirement_data = {}, copy.deepcopy(list(criteria))
    pending = set()
    for seq, event in enumerate(events):
        kind = event.get('kind')
        if kind == 'unreal_request':
            document = event['document']
            ident = document.get('run_id', str(seq))
            requests[ident] = document
            pending.add(ident)
            command_count += len(document.get('commands', []))
            phase = event.get('phase', phase)
        elif kind == 'unreal_response':
            document = requests.get(event.get('request_id'), {})
            pending.discard(event.get('request_id'))
            result = event['result']
            collect_identifiers(result)
            if document.get('dry_run'):
                continue
            changed = result.get('changed_objects', [])
            changes.update(changed)
            returned = {c['id']: c for c in result.get('commands', []) if isinstance(c, dict) and isinstance(c.get('id'), str)}
            wrote = False
            for command in document.get('commands', []):
                answer = returned.get(command['id'], {})
                action = command['action']
                if action == 'system.capabilities' and answer.get('success'):
                    capabilities = copy.deepcopy(answer.get('data', {}))
                    available = [a if isinstance(a, str) else a['name'] for a in capabilities.get('actions', [])]
                if action in {'backend.capabilities', 'backend.describe'} and answer.get('success'):
                    metadata = answer.get('data', {})
                    records = metadata.get('backends', []) if action == 'backend.capabilities' else [metadata]
                    if action == 'backend.capabilities':
                        backends.clear()
                    for record in records:
                        if isinstance(record, dict) and isinstance(record.get('backend_id'), str):
                            backends[record['backend_id']] = copy.deepcopy(record)
                if is_mutating(command):
                    operations.append({'signature': command_key(command), 'action': action,
                                       'success': answer.get('success'), 'event_seq': seq,
                                       'command_id': command['id']})
                    wrote = True
                elif answer.get('success'):
                    reads[command_key(command)] = signature({'epoch': epoch, 'data': answer.get('data')})
                if answer.get('success') is False:
                    last_error = {'category': answer.get('error_code', 'execution'), 'error': answer.get('error'), 'event_seq': seq}
            if wrote:
                epoch += 1
                checks = {}
        elif kind == 'task_preparation':
            requirement_data = copy.deepcopy(event['preparation'].get('criteria', requirement_data))
        elif kind == 'tool_help':
            help_cache[event['query']] = copy.deepcopy(event['result'])
        elif kind == 'model_request':
            model_calls += 1
            selected = event.get('selected_tools', selected)
        elif kind == 'verification':
            checks = {c['id']: c['success'] for c in event['checks']}
        elif kind == 'recovery_started':
            recoveries += 1
            last_error = event['failure']
        elif kind == 'recovery_duplicate':
            recoveries -= 1
        elif kind == 'recovery_decision':
            strategies.append({'decision': event['decision'], 'basis': event.get('basis')})
        elif kind in {'model_error', 'policy_rejected', 'recovery_rejected'}:
            last_error = {k: event[k] for k in ('category', 'error') if k in event}
    # Facts are keyed by read identity, not chronology: alternating A/B/A cannot
    # manufacture progress. Mutation epoch permits legitimate fresh reads.
    basis = signature({'capabilities': capabilities, 'reads': reads, 'epoch': epoch,
                       'help': help_cache, 'checks': checks})
    return {'version': 1, 'original_task': task, 'intent': task, 'requirements': requirement_data,
            'phase': phase, 'capabilities': capabilities, 'runtime_available': sorted(available),
            'backends': backends, 'backend_revision': signature({'runtime': capabilities, 'backends': backends}),
            'known_schemas': sorted(set(available) & set(ACTION_METADATA)), 'help_cache': help_cache,
            'selected_tools': selected, 'operations': operations, 'confirmed_changes': sorted(changes),
            'exact_identifiers': sorted(identifiers),
            'remaining_checks': [c['id'] for c in requirement_data if checks.get(c['id']) is not True],
            'checks': checks, 'last_error': last_error, 'strategies': strategies, 'basis': basis,
            'mutation_epoch': epoch, 'pending_requests': sorted(pending),
            'budgets_used': {'model_requests': model_calls, 'commands': command_count, 'recoveries': recoveries}}


def strategy_key(decision):
    # Explanations do not make an otherwise identical strategy new.
    value = {k: v for k, v in decision.items() if k not in {'reason', 'commands'}}
    if 'commands' in decision:
        value['commands'] = [command_key(c) for c in decision['commands']]
    if isinstance(value.get('approach'), str):
        value['approach'] = ' '.join(value['approach'].casefold().split())
    return signature(value)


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
