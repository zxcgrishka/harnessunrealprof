"""Translate a model proposal into a sequence of reviewed, read-back graph edits."""
import copy

from ..contracts.action_contract import check, is_mutating, validate_document
from .behavior_ir import BEHAVIOR_SCHEMA, compile_behavior, inspect_command, lower_behavior
from ...unreal.contracts.identity import command_key
from ...security import signature
from ..state import project_state, summary
from ...planning.dependency_plan import build_plan


def interrupted_behavior(events):
    """Recover intent after budget exhaustion, never replay command batches."""
    for index in range(len(events) - 1, -1, -1):
        kind = events[index].get('kind')
        if kind in {'graph_readback', 'criteria_superseded', 'host_build', 'verification'}:
            return None
        if kind in {'behavior_proposal', 'behavior_resumed'}:
            break
    else:
        return None
    try:
        program = lower_behavior(events[index]['program'])
    except (ValueError, KeyError, TypeError):
        return None
    pending = None
    edited = compile_pending = False
    for event in events[index + 1:]:
        kind = event.get('kind')
        if kind == 'unreal_request':
            doc = event['document']
            if doc.get('dry_run') or not any(is_mutating(c) for c in doc['commands']):
                continue
            if pending or event.get('phase') != 'action':
                return None
            for cmd in doc['commands']:
                args = cmd['arguments']
                if (not cmd['id'].startswith('behavior_') or cmd['action'] not in {
                        'blueprint.graph.add_node', 'blueprint.graph.connect',
                        'blueprint.graph.set_pin_value', 'blueprint.compile'}
                        or args.get('blueprint') != program['blueprint']
                        or (cmd['action'] != 'blueprint.compile' and
                            args.get('graph', 'EventGraph') != program.get('graph', 'EventGraph'))):
                    return None
            pending = doc
        elif kind == 'unreal_response' and pending:
            result = event['result']
            if (not result.get('success') or not pending.get('run_id')
                    or event.get('request_id') != pending['run_id']
                    or result.get('run_id', pending['run_id']) != pending['run_id']
                    or [(c['id'], c['action']) for c in result['commands']] !=
                       [(c['id'], c['action']) for c in pending['commands']]
                    or any(not c.get('success') or c.get('skipped') for c in result['commands'])):
                return None
            edited = True
            compile_pending = pending['commands'][-1]['action'] != 'blueprint.compile'
            pending = None
    # A proposal may have exhausted the final step in local validation,
    # before any commands were emitted. Reconcile only the last such intent
    # against fresh evidence. It must still pass regular validation and review.
    rejected = events[-1].get('kind') == 'behavior_rejected'
    if (edited or rejected) and pending is None:
        return copy.deepcopy(program), compile_pending


def planning_view(criteria, history, attempt_start):
    state = project_state(history, attempt_start)
    dag = build_plan(criteria, state)
    view = summary(state)
    view['goals'] = [{k: row[k] for k in ('id', 'status', 'depends_on', 'intent')}
                     for row in dag['nodes']]
    view['ready'] = dag['ready']
    view['blocked'] = dag['blocked']
    return state, dag, view


def bindings_for(program, history):
    """Derive GUIDs only from confirmed writes to this exact graph and node definition."""
    expected = {n['id']: n for n in program['nodes'] if not n.get('existing_guid')}
    bindings = {}
    for row in history:
        doc, response = row.get('document', {}), row.get('result', {})
        if (row.get('phase') != 'action' or not isinstance(response, dict)
                or doc.get('dry_run') or response.get('dry_run')):
            continue
        replies = {r['id']: r for r in response.get('commands', [])}
        for cmd in doc.get('commands', []):
            if cmd['action'] != 'blueprint.graph.add_node':
                continue
            args = cmd['arguments']
            ident = args.get('node_id')
            if (ident not in expected or args['blueprint'].split('.')[0] != program['blueprint'].split('.')[0]
                    or args.get('graph', 'EventGraph') != program.get('graph', 'EventGraph')):
                continue
            reply = replies.get(cmd['id'], {})
            if not reply.get('success') or reply.get('skipped'):
                continue
            data = reply.get('data') or {}
            guid = data.get('node_guid')
            if (args['node'] != expected[ident]['node'] or not guid or data.get('node_id') != ident
                    or reply.get('action') != cmd['action'] or bindings.get(ident, guid) != guid):
                raise ValueError('Unresolved node identity. Inspect the graph and specify existing_guid for ' + ident)
            bindings[ident] = guid
    return bindings


def graph_batch(program, state, history, catalog, limit):
    check(program, BEHAVIOR_SCHEMA, 'behavior', allow_refs=False)
    query = inspect_command(program)
    if not any(m['name'] == query['action'] for m in catalog):
        raise ValueError('Graph inspection unavailable')
    key = command_key(query)
    observation = next((o['data'] for o in state['observations'] if o['key'] == key and o['current']), None)
    if observation is None:
        return [query]
    if not isinstance(observation.get('nodes'), list) or observation.get('truncated'):
        raise ValueError('Incomplete graph inspection')
    diff = compile_behavior(program, observation, catalog, limit=min(limit, 20),
                            bindings=bindings_for(program, history))
    return diff['commands']


def play_checkpoint(criteria, objective):
    """Only run a host-selected prefix. Never edit the original acceptance command."""
    if not objective or objective.get('intent') != 'implement_behavior' or not objective.get('last_step'):
        return None
    check_id = objective['checks'][0]
    probe = next((c for c in criteria if c['id'] == check_id), None)
    if not probe or probe['command']['action'] != 'gameplay.verify_startup':
        return None
    cmd = copy.deepcopy(probe['command'])
    steps = cmd['arguments']['steps']
    end = objective['last_step']
    if not 0 < end < len(steps):
        return None
    cmd['arguments']['steps'] = steps[:end]
    try:
        validate_document({'commands': [cmd]})
    except ValueError:
        # Some constraints span segments. Keep the intact scenario available.
        return None
    return dict(id=check_id, command=cmd, key=signature([check_id, cmd]))
