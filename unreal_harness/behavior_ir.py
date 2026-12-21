"""Compile declarative behavior into inspected, bounded graph differences."""
import copy

from .action_contract import NODE_SCHEMAS, GAME, STR, NAME, PATH, obj, arr, check, validate_document
from .control import signature


END = obj(dict(node=STR, pin=STR), ['node', 'pin'])
LINK = obj({'from': END, 'to': END}, ['from', 'to'])
GRAPH_SCHEMA = obj(dict(
    blueprint=GAME, graph=STR,
    nodes=arr(obj(dict(id=NAME, node={'anyOf': list(NODE_SCHEMAS.values())},
                       existing_guid=STR, defaults={'type': 'object', 'additionalProperties': STR}), ['id', 'node']), 1, 200),
    links=arr(LINK, 0, 1000),
    sequences=arr(arr(STR, 2, 100), 0, 100),
    branches=arr(obj(dict(node=STR, condition=END, then=arr(STR, 1, 100),
                          otherwise=arr(STR, 1, 100)), ['node', 'condition', 'then']), 0, 100)
), ['blueprint', 'nodes'])

IDENTITY = dict(id=NAME, existing_guid=STR)
FLOW = obj(dict(
    start=obj(dict(**IDENTITY, event={'anyOf': [NODE_SCHEMAS['event'], NODE_SCHEMAS['custom_event']]}),
              ['id', 'event']),
    steps=arr({'anyOf': [
        obj(dict(**IDENTITY, set=STR, value=STR), ['id', 'set', 'value']),
        obj(dict(**IDENTITY, call=STR, owner_class=PATH, defaults={'type': 'object', 'additionalProperties': STR}),
            ['id', 'call', 'owner_class'])]}, 1, 99)), ['start', 'steps'])
BEHAVIOR_SCHEMA = {'anyOf': [GRAPH_SCHEMA, obj(dict(blueprint=GAME, graph=STR, flows=arr(FLOW, 1, 100)),
                                               ['blueprint', 'flows'])]}

BEHAVIOR_GUIDE = (
    'For linear behavior prefer flows: each has start {id,event:{kind:event,owner_class,function}} '
    'and steps [{id,set:variableName,value:literalString},{id,call:functionName,owner_class,defaults}]. '
    'Use a distinct stable id per occurrence. Reuse that id for revisions of the same node. '
    'A new call id means a new occurrence unless already wired at that exact site. '
    'For an existing call elsewhere specify its inspected existing_guid. For other behavior use nodes. '
    'Describe behavior as stable named nodes, sequences of execution node IDs, branches and data links. '
    'Nodes use the provided canonical kinds, including event, custom_event, function_call, variable_set and branch. '
    'sequences wire execution automatically using inspected pins. branches specify node, condition output endpoint, '
    'then and optional otherwise sequences. Each input takes one source. Do not chain predicates into '
    'numeric inputs: use branches for conditional execution. defaults map unlinked input pins to literal strings. '
    'Use existing_guid only from observations. The host creates missing nodes, inspects their actual pins, '
    'then applies a minimal difference. Existing external links are never removed automatically. '
    'Compilation and full acceptance remain required after the graph is implemented.')


def lower_behavior(program):
    check(program, BEHAVIOR_SCHEMA, 'behavior', allow_refs=False)
    if 'flows' not in program:
        return program
    result = dict(blueprint=program['blueprint'], graph=program.get('graph', 'EventGraph'), nodes=[], sequences=[])
    for flow in program['flows']:
        sequence = []
        for item in [flow['start'], *flow['steps']]:
            spec = {key: item[key] for key in IDENTITY if key in item}
            if 'event' in item:
                spec['node'] = item['event']
            elif 'set' in item:
                spec.update(node=dict(kind='variable_set', variable_name=item['set']),
                            defaults={item['set']: item['value']})
            else:
                spec.update(node=dict(kind='function_call', owner_class=item['owner_class'], function=item['call']),
                            defaults=item.get('defaults', {}))
            result['nodes'].append(spec)
            sequence.append(spec['id'])
        result['sequences'].append(sequence)
    check(result, GRAPH_SCHEMA, 'behavior', allow_refs=False)
    return result


def _edges(program, nodes):
    """Unify all three ways to describe wiring before scheduling any writes.

    None denotes the sole execution pin, resolved from the actual node later.
    """
    edges = {}
    destinations, outputs = {}, {}

    def add(src, dst):
        for ident in (src[0], dst[0]):
            if ident not in nodes:
                raise ValueError('Unknown behavior endpoint: ' + ident)
        # Standard K2 execution pins can occur in both explicit links and
        # sequences. Keep named outputs of multi-way nodes distinct.
        source_kind = nodes[src[0]]['node']['kind']
        if src[1] == 'then' and source_kind in {'event', 'custom_event', 'variable_set'}:
            src = (src[0], None)
        if dst[1] == 'execute' and nodes[dst[0]]['node']['kind'] in {'branch', 'variable_set'}:
            dst = (dst[0], None)
        if dst[1] in nodes[dst[0]].get('defaults', {}):
            raise ValueError('Input has both a default and a link: ' + str(dst))
        if dst in destinations and destinations[dst] != src:
            raise ValueError(f'Conflicting sources for {dst}: {destinations[dst]} and {src}. '
                             'Choose one source or combine them explicitly.')
        destinations[dst] = src
        if src[1] is None or (source_kind == 'branch' and src[1] in ('then', 'else')):
            if src in outputs and outputs[src] != dst:
                raise ValueError(f'Execution output {src} targets both {outputs[src]} and {dst}')
            outputs[src] = dst
        edges[src, dst] = None

    def sequence(ids):
        for left, right in zip(ids, ids[1:]):
            add((left, None), (right, None))

    for link in program.get('links', []):
        add((link['from']['node'], link['from']['pin']), (link['to']['node'], link['to']['pin']))
    for ids in program.get('sequences', []):
        sequence(ids)
    for branch in program.get('branches', []):
        ident = branch['node']
        if nodes.get(ident, {}).get('node', {}).get('kind') != 'branch':
            raise ValueError('Branch requires a branch node')
        add((branch['condition']['node'], branch['condition']['pin']), (ident, 'Condition'))
        for field, output in [('then', 'then'), ('otherwise', 'else')]:
            ids = branch.get(field, [])
            if ids:
                add((ident, output), (ids[0], None))
                sequence(ids)
    return list(edges)


def _pin(node, name, direction):
    matches = [p for p in node['pins'] if p['direction'] == direction and
               (p['category'] == 'exec' if name is None else p['name'] == name)]
    if len(matches) != 1:
        raise ValueError(f"Missing or ambiguous {direction} pin {name or 'exec'} on {node['guid']}")
    return matches[0]


def _check_identity(desc, actual, ident):
    kind = desc['kind']
    native = {'branch': 'IfThenElse', 'function_call': 'CallFunction', 'event': 'Event',
              'custom_event': 'CustomEvent', 'variable_get': 'VariableGet', 'variable_set': 'VariableSet'}
    cls = actual.get('class', '').split('.')[-1]
    if cls.startswith('K2Node_') and kind in native and cls != 'K2Node_' + native[kind]:
        raise ValueError(f'Bound node kind differs for {ident}: {cls} vs {kind}')
    if 'function' in desc and (actual.get('function_name') != desc['function']
                               or actual.get('owner_class') != desc['owner_class']):
        raise ValueError('Bound function differs: ' + ident)
    if 'variable_name' in desc:
        direction = 'input' if kind == 'variable_set' else 'output'
        if not any(p['name'] == desc['variable_name'] and p['direction'] == direction for p in actual['pins']):
            raise ValueError('Bound variable differs: ' + ident)


def _resolve_sites(edges, nodes, observed, found, claimed):
    """Follow exclusive sockets from known identities, never a shared data output.

    A wired input identifies its producer. A wired execution output identifies
    its successor. A data output can feed many identical calls and cannot pick one.
    """
    changed = True
    while changed:
        changed = False
        for source, target in edges:
            if (source[0] in found) == (target[0] in found):
                continue
            forward = source[0] in found
            anchor, other = (source, target) if forward else (target, source)
            pin = _pin(found[anchor[0]], anchor[1], 'output' if forward else 'input')
            exclusive = forward if pin['category'] == 'exec' else not forward
            if not exclusive or not pin.get('linked_to'):
                continue
            links = set(pin['linked_to'])
            if len(links) != 1:
                raise ValueError(f'Ambiguous wired site {anchor}. Specify existing_guid for {other[0]}')
            guid, _, name = next(iter(links)).partition(':')
            candidate = observed.get(guid)
            ident = other[0]
            spec = nodes[ident]
            if not candidate or guid in claimed:
                raise ValueError(f'Occupied site {anchor} points to {guid}. Review the existing connection.')
            if spec['node']['kind'] not in {'branch', 'variable_get', 'variable_set', 'event', 'function_call'}:
                raise ValueError(f'Inspect {guid} and specify existing_guid for {ident}')
            _check_identity(spec['node'], candidate, ident)
            endpoint = _pin(candidate, other[1], 'input' if forward else 'output')
            if endpoint['name'] != name:
                raise ValueError(f'Occupied site {anchor} points to {guid}:{name}, not {other}')
            for key, value in spec.get('defaults', {}).items():
                literal = _pin(candidate, key, 'input')
                if literal.get('linked_to') or literal.get('default_value') != value:
                    raise ValueError(f'Existing {ident} at {guid} differs on {key}. Inspect before using existing_guid.')
            claimed.add(guid)
            found[ident] = candidate
            changed = True


def inspect_command(program):
    return dict(id='behavior_inspect', action='blueprint.graph.inspect',
                arguments=dict(blueprint=program['blueprint'], graph=program.get('graph', 'EventGraph')))


def update_bindings(bindings, responses):
    """Store only confirmed node identities. Caller scopes this map to one program/graph."""
    result = dict(bindings or {})
    for envelope in responses:
        if envelope.get('dry_run'):
            continue
        for reply in envelope.get('commands', []):
            data = reply.get('data') or {}
            if (reply.get('action') == 'blueprint.graph.add_node' and reply.get('success') is True
                    and not reply.get('skipped') and data.get('node_id') and data.get('node_guid')):
                result[data['node_id']] = data['node_guid']
    return result


def compile_behavior(program, observation, catalog=None, *, limit=12, bindings=None):
    """Plan one batch. Observations and durable bindings are evidence, never authority."""
    program = lower_behavior(program)
    if type(limit) is not int or not 1 <= limit <= 20:
        raise ValueError('Behavior batch limit must be between 1 and 20')
    nodes = {n['id']: n for n in program['nodes']}
    if len(nodes) != len(program['nodes']):
        raise ValueError('Behavior node IDs must be unique')
    edges = _edges(program, nodes)
    args = dict(blueprint=program['blueprint'], graph=program.get('graph', 'EventGraph'))
    commands = []

    def emit(action, **arguments):
        commands.append(dict(id='behavior_' + str(len(commands)), action=action,
                             arguments=dict(args, **arguments)))

    def result(pending):
        batch = commands[:limit]
        validate_document(dict(commands=batch)) if batch else None
        if catalog is not None:
            allowed = {m['name'] for m in catalog}
            missing = {c['action'] for c in batch} - allowed
            if missing:
                raise ValueError('Unavailable behavior contracts: ' + ', '.join(sorted(missing)))
        return dict(commands=batch, pending_inspection=pending,
                    desired_hash=signature(program), verification=[inspect_command(program)],
                    complete=not commands and not pending)

    if observation is None:
        return result(True)
    target = observation.get('blueprint', '').split('.')[0]
    if target != args['blueprint'].split('.')[0] or observation.get('graph', 'EventGraph') != args['graph']:
        raise ValueError('Graph observation belongs to another target')
    observed = {n['guid']: n for n in observation['nodes']}
    found = {}
    claimed = set()
    for ident, spec in nodes.items():
        guid = spec.get('existing_guid') or (bindings or {}).get(ident)
        desc = spec['node']
        if not guid and desc['kind'] == 'event':
            # Engine events are unique entry points. Ordinary calls are not.
            candidates = [n for n in observed.values() if n.get('function_name') == desc['function']
                          and n.get('owner_class') == desc['owner_class']
                          and n.get('class', '').split('.')[-1] in ('', 'K2Node_Event')]
            if len(candidates) > 1:
                raise ValueError('Ambiguous event requires a GUID: ' + ident)
            if candidates:
                guid = candidates[0]['guid']
        if guid:
            if guid not in observed:
                raise ValueError('Bound node no longer exists: ' + ident)
            if guid in claimed:
                raise ValueError('Multiple IDs refer to one node: ' + ident)
            _check_identity(desc, observed[guid], ident)
            claimed.add(guid)
            found[ident] = observed[guid]

    _resolve_sites(edges, nodes, observed, found, claimed)
    desired_inputs, exec_outputs = {}, set()
    for source, target in edges:
        if source[0] not in found or target[0] not in found:
            continue
        src, dst = found[source[0]], found[target[0]]
        a = _pin(src, source[1], 'output')
        b = _pin(dst, target[1], 'input')
        # K2 can connect a single-precision real to a double directly. Let
        # CanCreateConnection validate the concrete pins. Never infer narrowing.
        widening = (a['category'] == b['category'] == 'real' and
                    a.get('subcategory') == 'float' and b.get('subcategory') == 'double')
        if not widening and (a['category'] != b['category'] or a.get('subcategory', '') != b.get('subcategory', '')):
            raise ValueError('Pin types differ: {}.{} ({}/{}) -> {}.{} ({}/{}). Supply an explicit conversion node'.format(
                source[0], a['name'], a['category'], a.get('subcategory', ''),
                target[0], b['name'], b['category'], b.get('subcategory', '')))
        address = (dst['guid'], b['name'])
        origin = src['guid'] + ':' + a['name']
        if address in desired_inputs:
            if desired_inputs[address] == origin:
                continue
            raise ValueError('Multiple sources for one input')
        if a['category'] == 'exec':
            if origin in exec_outputs or set(a.get('linked_to', [])) - {dst['guid'] + ':' + b['name']}:
                raise ValueError('Execution output already connected. Review the existing graph first')
            exec_outputs.add(origin)
        desired_inputs[address] = origin
        if origin in b.get('linked_to', []):
            continue
        # K2 supports execution paths converging at an explicit existing
        # destination. The native bridge refuses any replacement of links.
        join = b['category'] == 'exec' and nodes[target[0]].get('existing_guid') == dst['guid']
        if b.get('linked_to') and not join:
            raise ValueError('Existing connection must be explicitly reviewed before replacement')
        emit('blueprint.graph.connect', **{'from': dict(node=src['guid'], pin=a['name']),
                                          'to': dict(node=dst['guid'], pin=b['name'])})
    if len(found) != len(nodes):
        # Check existing sites first, then stage only missing nodes. Wiring
        # waits for a new inspection with the native pin definitions.
        commands.clear()
        for index, (ident, spec) in enumerate(nodes.items()):
            if ident not in found:
                emit('blueprint.graph.add_node', node_id=ident, node=copy.deepcopy(spec['node']), position=[index * 320, 0])
        return result(True)
    for ident, spec in nodes.items():
        for name, value in spec.get('defaults', {}).items():
            node = found[ident]
            p = _pin(node, name, 'input')
            if (node['guid'], name) in desired_inputs or p.get('linked_to') or p['category'] == 'exec':
                raise ValueError('Default cannot overwrite a connected or execution pin')
            if p.get('default_value') != value:
                emit('blueprint.graph.set_pin_value', node=node['guid'], pin=name, value=value)
    return result(bool(commands))
