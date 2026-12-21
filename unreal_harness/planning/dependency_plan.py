"""Order immutable acceptance goals and expose minimal evidence refresh requests."""
import copy

from ..verification.acceptance import evaluate_criteria
from ..unreal.contracts.identity import command_key
from ..unreal.state import targets


def build_plan(criteria, state, dependencies=None):
    """Create a deterministic DAG. Never execute commands or change fixed predicates."""
    identifiers = [c['id'] for c in criteria]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError('Duplicate criterion ID')
    by_id = {c['id']: c for c in criteria}
    observations = {o['key']: o for o in state['observations']}
    technical = [c['id'] for c in criteria if c['command']['action'] != 'gameplay.verify_startup']
    edges = {ident: set() for ident in identifiers}
    if dependencies is not None:
        if set(dependencies) - set(identifiers):
            raise ValueError('Unknown dependency goal')
        for ident, parents in dependencies.items():
            if not isinstance(parents, (list, tuple, set)) or set(parents) - set(identifiers):
                raise ValueError('Unknown dependency')
            edges[ident].update(parents)
    for criterion in criteria:
        ident, command = criterion['id'], criterion['command']
        if command['action'] == 'gameplay.verify_startup':
            edges[ident].update(technical)
        elif command['action'] != 'asset.inspect':
            subject = targets(command.get('arguments', {}))
            edges[ident].update(c['id'] for c in criteria if c['command']['action'] == 'asset.inspect'
                                and subject.intersection(targets(c['command'].get('arguments', {}))))
        comparison = criterion.get('compare_to', {}).get('criterion_id')
        if comparison:
            if comparison not in edges:
                raise ValueError('Unknown comparison criterion')
            # A comparison reads another result, even if its own predicate
            # failed. It does not impose an execution order on those checks.
    order, remaining = [], dict(edges)
    while remaining:
        available = [ident for ident in identifiers if ident in remaining and not remaining[ident].difference(order)]
        if not available:
            raise ValueError('Dependency cycle')
        order.extend(available)
        for ident in available:
            del remaining[ident]
    responses = {}
    for criterion in criteria:
        cmd = criterion['command']
        obs = observations.get(command_key(cmd))
        if obs and obs['current'] and obs['success'] and cmd['action'] != 'gameplay.verify_startup':
            responses[criterion['id']] = dict(success=True, commands=[
                dict(id=cmd['id'], action=cmd['action'], success=True, data=obs['data'])])
    checks = {r['id']: r['success'] for r in evaluate_criteria(criteria, [responses.get(i, {}) for i in identifiers])}
    nodes, delta, matched = [], [], set()
    for ident in order:
        criterion = by_id[ident]
        cmd = criterion['command']
        observation = observations.get(command_key(cmd))
        status = 'unknown'
        behavioral = cmd['action'] == 'gameplay.verify_startup'
        if observation and not behavioral:
            status = 'stale'
            reference = criterion.get('compare_to', {}).get('criterion_id')
            if ident in responses and (not reference or reference in responses):
                status = 'satisfied' if checks[ident] else 'unmet'
        if status == 'satisfied':
            matched.add(ident)
        row = dict(id=ident, description=criterion.get('description', ident), status=status,
                   depends_on=sorted(edges[ident]), targets=sorted(targets(cmd.get('arguments', {}))),
                   intent='implement_behavior' if behavioral else 'prepare_asset',
                   command=copy.deepcopy(cmd))
        nodes.append(row)
        delta.append(dict(criterion_id=ident, status=status, needs_observation=status in {'unknown', 'stale'},
                          **({'refresh_command': copy.deepcopy(cmd)} if status in {'unknown', 'stale'} and not behavioral else {})))
    ready = [n['id'] for n in nodes if n['status'] != 'satisfied' and set(n['depends_on']) <= matched]
    return dict(version=1, revision=state['revision'], nodes=nodes, order=order, ready=ready,
                blocked=[n['id'] for n in nodes if n['status'] != 'satisfied' and n['id'] not in ready], delta=delta,
                observed_matches=[ident for ident in order if ident in matched],
                notice='Satisfied is a routing hint from fresh observations. Full acceptance remains mandatory.')


def next_objective(plan):
    """Select an executable goal without claiming completion from observations."""
    return next((copy.deepcopy(node) for node in plan['nodes'] if node['id'] in plan['ready']), None)
