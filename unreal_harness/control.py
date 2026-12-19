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
    return signature({'action': command['action'], 'arguments': command.get('arguments', {})})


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


def resolve_selection(catalog, selected, *, task='', criteria=(), known=(), read_only=False, limit=6):
    """Expand a router subset from canonical metadata; never grant permissions."""
    by_name = {m['name']: m for m in catalog}
    chosen = [name for name in known if name in by_name]
    roots = [ACTION_METADATA[name] for name in sorted(set(selected) | set(known)) if name in ACTION_METADATA]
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
    bounded = ordered[:limit]
    if not read_only and not any(m['mutates'] for m in bounded):
        write = next((m for m in ordered if m['mutates'] and m['name'] in selected),
                     next((m for m in ordered if m['mutates']), None))
        if write:
            bounded = [write, *bounded[:max(0, limit - 1)]]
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
    """Keep confirmed writes, and saves only for the current revision."""
    requests, writes, saves = {}, set(), set()
    for event in events:
        if event.get('kind') == 'unreal_request':
            doc = event['document']
            if not doc.get('dry_run'):
                requests[doc.get('run_id')] = doc['commands']
        elif event.get('kind') == 'unreal_response':
            commands = requests.pop(event.get('request_id'), [])
            outcomes = {c['id']: c for c in event['result'].get('commands', [])}
            for cmd in commands:
                reply = outcomes.get(cmd['id'], {})
                if not is_mutating(cmd) or reply.get('skipped'):
                    continue
                if reply.get('success') is False and not reply.get('changed_objects'):
                    continue
                if cmd['action'] in {'project.save', 'asset.save'}:
                    saves.add(command_key(cmd))
                else:
                    writes.add(command_key(cmd))
                    saves.clear()
    # A missing reply never authorizes replay.
    return writes | saves | {command_key(c) for batch in requests.values() for c in batch if is_mutating(c)}
