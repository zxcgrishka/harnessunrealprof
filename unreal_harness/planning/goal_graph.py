"""Dependency-aware scheduling grounded in persisted stage outcomes."""
import copy


def initialize(plan, stages=None):
    """Validate and annotate a graph atomically; legacy stages form a chain.

    Explicit ``depends_on=[]`` denotes an independent stage. User handoffs permit
    dependent scheduling while preserving deferred verification requirements.
    """
    items = copy.deepcopy(plan['items'])
    sources = items if stages is None else stages
    if len(sources) != len(items):
        raise ValueError('Stage graph length does not match the plan')
    ids = ['s' + str(i + 1) for i in range(len(items))]
    for index, (item, source) in enumerate(zip(items, sources)):
        source = source if isinstance(source, dict) else {}
        deps = source.get('depends_on', ids[index-1:index])
        if (not isinstance(deps, list) or any(not isinstance(d, str) or d not in ids for d in deps)
                or len(set(deps)) != len(deps) or ids[index] in deps):
            raise ValueError('Invalid stage dependencies')
        item.setdefault('dependencies_inferred', 'depends_on' not in source)
        item.update(stage_id=ids[index], depends_on=list(deps))
    visiting, visited = set(), set()
    by_id = {i['stage_id']: i for i in items}

    def visit(ident):
        if ident in visiting:
            raise ValueError('Cyclic stage dependencies')
        if ident in visited:
            return
        visiting.add(ident)
        for dep in by_id[ident]['depends_on']:
            visit(dep)
        visiting.remove(ident)
        visited.add(ident)

    for ident in ids:
        visit(ident)
    plan['items'] = items
    plan['graph_version'] = 1
    return plan


def select(plan):
    """Return the active stage or first available stage in stable plan order."""
    if not plan.get('graph_version'):
        initialize(plan)
    items = plan['items']
    active = [i for i in items if i['status'] == 'active']
    if len(active) > 1:
        raise ValueError('More than one stage is active')
    if active:
        return active[0]
    verified = {i['stage_id'] for i in items if i['status'] in {'verified', 'accepted_by_user'}}
    return next((i for i in items if i['status'] == 'planned'
                 and set(i['depends_on']) <= verified), None)


_LOCAL_PHASES = {'unsupported', 'verify', 'verification', 'partial_verification', 'agent', 'recovery', 'stagnation'}
_LOCAL_CATEGORIES = {'schema_validation', 'recovery_validation', 'business_invariant',
                     'unreal_execution', 'capability', 'verification', 'stagnation'}
_GLOBAL_MARKERS = {'unknown', 'unknown_execution', 'transport_unknown', 'permissions', 'permission',
                   'approval_required', 'clarification', 'paused', 'cancelled', 'declined',
                   'hooks', 'policy', 'pending', 'user_stop', 'denied', 'authorization'}


def _unsafe(value):
    if isinstance(value, dict):
        for key, entry in value.items():
            if key in {'execution_status', 'category', 'error_category', 'phase', 'outcome', 'status', 'error_code'}:
                if isinstance(entry, str) and entry.casefold() in _GLOBAL_MARKERS:
                    return True
            if key in {'pending_request', 'pending_requests', 'pending', 'requires_approval', 'pause_requested', 'cancelled'} and entry:
                return True
            # Pending requirements and data fields describe work, not pending execution.
            if key in {'history', 'result', 'results', 'commands', 'control', 'failure', 'problem'} and _unsafe(entry):
                return True
    elif isinstance(value, list):
        return any(_unsafe(entry) for entry in value)
    return False


def defer(plan, item, result):
    """Defer a known local failure, retaining its evidence and failed status.

    Partial writes require explicit reconciliation by the execution layer.
    Model prose cannot confer reconciliation or change authorization.
    """
    if (item not in plan['items'] or item.get('status') != 'active'
            or result.get('success') is not False or result.get('phase') not in _LOCAL_PHASES
            or result.get('hook_errors') or result.get('continuation') == 'requires_execution_reconciliation'
            or result.get('exception_type') and result.get('error_category') == 'business_invariant'
            or (result.get('phase') in {'agent', 'recovery'}
                and result.get('error_category') not in _LOCAL_CATEGORIES)
            or _unsafe(result)
            or ((result.get('partial_changes') or result.get('changed_objects'))
                and result.get('reconciled') is not True and not _successful_writes(result))):
        return False
    phase = result['phase']
    category = ('capability' if phase == 'unsupported' else 'verification' if phase in {'verify', 'verification', 'partial_verification'}
                else 'strategy')
    issue = dict(category=category, phase=phase, task_id=result.get('task_id'),
                 error=str(result.get('error', ''))[:1600],
                 checks=copy.deepcopy(result.get('latest_acceptance', [])),
                 resolved=False)
    if result.get('verification_gaps'):
        issue['verification_gaps'] = copy.deepcopy(result['verification_gaps'])
    item.update(status='blocked', blockage=issue)
    return True


def _successful_writes(result):
    from ..unreal.contracts.action_contract import is_mutating
    observed = False
    for entry in result.get('history', []):
        document = entry.get('document') or {}
        reply = entry.get('result') or {}
        if document.get('dry_run') or reply.get('dry_run'):
            continue
        responses = {c.get('id'): c for c in reply.get('commands', [])}
        for command in document.get('commands', []):
            if not is_mutating(command):
                continue
            observed = True
            if responses.get(command.get('id'), {}).get('success') is not True:
                return False
    return observed
