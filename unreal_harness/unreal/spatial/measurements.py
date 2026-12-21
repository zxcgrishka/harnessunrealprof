"""Compile declarative centimeter layouts into ordinary audited scene commands.

Centers describe the geometric center of each pattern. Steps are world-space
vectors. Rotation is Unreal pitch/yaw/roll in degrees and affects each instance,
not the placement axes. No scripts or runtime mutation are executed here.
"""
import math
from copy import deepcopy
from itertools import product

from ..contracts.action_contract import check, obj, arr, validate_document


MAX_OBJECTS = 2000


def spatial_schema():
    number = {'type': 'number'}
    vector = arr(number, 3, 3)
    count = {'type': 'integer', 'minimum': 1, 'maximum': MAX_OBJECTS}
    patterns = [
        obj({'kind': {'const': 'single'}}, ['kind']),
        obj({'kind': {'const': 'line'}, 'count': count, 'step': vector}, ['kind', 'count', 'step']),
        obj({'kind': {'const': 'grid'}, 'counts': arr(count, 3, 3), 'step': vector}, ['kind', 'counts', 'step']),
        obj({'kind': {'const': 'radial'}, 'count': count,
             'radius': {'type': 'number', 'exclusiveMinimum': 0},
             'start_angle': number, 'sweep_angle': {'type': 'number', 'exclusiveMinimum': 0, 'maximum': 360},
             'orient': {'enum': ['fixed', 'radial', 'tangent']}}, ['kind', 'count', 'radius']),
    ]
    group = obj({
        'name': {'type': 'string', 'pattern': r'^[A-Za-z][A-Za-z0-9_]{0,63}$'},
        'shape': {'enum': ['cube', 'sphere', 'cylinder', 'cone', 'plane']},
        'center': vector,
        'size': arr({'type': 'number', 'exclusiveMinimum': 0}, 3, 3),
        'rotation': vector,
        'pattern': {'oneOf': patterns},
        'material': {'type': 'string', 'pattern': r'^/(?:Game|Engine)/'},
        'color': arr({'type': 'number', 'minimum': 0, 'maximum': 1}, 4, 4),
    }, ['name', 'shape', 'center', 'size', 'pattern'])
    return obj({'groups': arr(group, 1, 200)}, ['groups'])


def _finite(value):
    if isinstance(value, dict):
        for item in value.values():
            _finite(item)
    elif isinstance(value, list):
        for item in value:
            _finite(item)
    elif isinstance(value, (int, float)) and (isinstance(value, bool) or not math.isfinite(value)):
        raise ValueError('Layout numbers must be finite and cannot be booleans')


def compile_layout(plan, max_objects=200):
    """Return deterministic commands without altering the input or the world.

    Line and grid patterns are centered, including even instance counts. Radial
    patterns occupy XY at the center's Z. Full circles omit the duplicate end
    point, partial arcs include both endpoints. Names must be unique globally.
    Each output command still needs regular authority, preflight and read-back.
    """
    if type(max_objects) is not int or not 1 <= max_objects <= MAX_OBJECTS:
        raise ValueError('max_objects must be an integer from 1 to 2000')
    check(plan, spatial_schema(), 'layout', allow_refs=False)
    _finite(plan)
    total = 0
    for group in plan['groups']:
        pattern = group['pattern']
        if any(size <= 0 for size in group['size']):
            raise ValueError('Layout sizes must be positive')
        if pattern['kind'] == 'radial' and (pattern['radius'] <= 0 or not 0 < pattern.get('sweep_angle', 360) <= 360):
            raise ValueError('Radial radius and sweep must be positive, sweep at most 360')
        count = math.prod(pattern['counts']) if pattern['kind'] == 'grid' else pattern.get('count', 1)
        total += count
        if total > max_objects:
            raise ValueError('Layout exceeds object budget of ' + str(max_objects))
        if 'color' in group and 'material' in group:
            raise ValueError('Choose material or color for ' + group['name'])
        if pattern['kind'] == 'line' and count > 1 and not any(pattern['step']):
            raise ValueError('Line step cannot be zero for repeated instances')
        if pattern['kind'] == 'grid' and any(n > 1 and step == 0 for n, step in zip(pattern['counts'], pattern['step'])):
            raise ValueError('Repeated grid axes require nonzero steps')
    commands, labels = [], set()
    for group in plan['groups']:
        pattern = group['pattern']
        kind = pattern['kind']
        rotation = group.get('rotation', [0, 0, 0])
        if kind == 'grid':
            placements = (([(i - (n - 1) / 2) * s for i, n, s in zip(indices, pattern['counts'], pattern['step'])], 0)
                          for indices in product(*(range(n) for n in pattern['counts'])))
        elif kind == 'line':
            placements = (([(i - (pattern['count'] - 1) / 2) * s for s in pattern['step']], 0)
                          for i in range(pattern['count']))
        elif kind == 'radial':
            count, sweep = pattern['count'], pattern.get('sweep_angle', 360)
            divisor = count if sweep == 360 or count == 1 else count - 1
            def radial():
                for i in range(count):
                    angle = pattern.get('start_angle', 0) + sweep * i / divisor
                    rad = math.radians(angle)
                    orient = pattern.get('orient', 'fixed')
                    yield ([pattern['radius'] * math.cos(rad), pattern['radius'] * math.sin(rad), 0],
                           angle + (90 if orient == 'tangent' else 0) if orient != 'fixed' else 0)
            placements = radial()
        else:
            placements = [([0, 0, 0], 0)]
        for index, (offset, yaw) in enumerate(placements, 1):
            label = group['name'] if kind == 'single' else '{}_{:03d}'.format(group['name'], index)
            if label in labels:
                raise ValueError('Duplicate generated label: ' + label)
            labels.add(label)
            scale = [size / base for size, base in zip(group['size'], [100, 100, 4 if group['shape'] == 'plane' else 100])]
            args = {'shape': group['shape'], 'actor_label': label, 'transform': {
                'location': [c + d for c, d in zip(group['center'], offset)],
                'rotation': [rotation[0], rotation[1] + yaw, rotation[2]], 'scale': scale}}
            args.update({key: deepcopy(group[key]) for key in ('material', 'color') if key in group})
            _finite(args)
            commands.append({'id': 'layout_' + str(len(commands) + 1), 'action': 'level.create_primitive', 'arguments': args})
    # Validate in transport-sized batches without silently applying permissions.
    for offset in range(0, len(commands), 200):
        validate_document({'commands': commands[offset:offset + 200]})
    return commands
