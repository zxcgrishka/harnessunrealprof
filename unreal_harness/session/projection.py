"""Project a trace into per-session evidence and progress."""
import copy
from ..diagnostics.observability import IDENTIFIERS
from ..unreal.contracts.action_contract import ACTION_METADATA, is_mutating
from ..unreal.contracts.identity import command_key, semantic_result
from ..security import signature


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
