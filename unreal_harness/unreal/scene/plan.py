"""Compile independent final-state checks for a bounded scene plan."""
from copy import deepcopy
import json
import math
import re

from ..contracts.action_contract import references, validate_document
from ..recipes import coverage_errors

SCENE_WRITES = {'level.create_primitive', 'level.set_actor_transform', 'level.spawn_actor'}


def primitive_aabb(shape, location, rotation, scale):
    loc = [float(x) for x in (location or [0.0, 0.0, 0.0])]
    rot = [float(x) for x in (rotation or [0.0, 0.0, 0.0])]
    scl = [abs(float(x)) for x in (scale or [1.0, 1.0, 1.0])]
    hx, hy = 50.0 * scl[0], 50.0 * scl[1]
    hz = (2.0 if shape == 'plane' else 50.0) * scl[2]
    if shape == 'sphere':
        ext = [hx, hy, hz]
    else:
        p, y, r = math.radians(rot[0]), math.radians(rot[1]), math.radians(rot[2])
        cp, sp = math.cos(p), math.sin(p)
        cy, sy = math.cos(y), math.sin(y)
        cr, sr = math.cos(r), math.sin(r)
        r00, r10, r20 = cp * cy, cp * sy, sp
        r01, r11, r21 = sr * sp * cy - cr * sy, sr * sp * sy + cr * cy, -sr * cp
        r02, r12, r22 = -cr * sp * cy - sr * sy, -cr * sp * sy + sr * cy, cr * cp
        ext = [
            abs(r00) * hx + abs(r01) * hy + abs(r02) * hz,
            abs(r10) * hx + abs(r11) * hy + abs(r12) * hz,
            abs(r20) * hx + abs(r21) * hy + abs(r22) * hz,
        ]
    return {'center': loc, 'extent': ext}


def aabb_gap(box_a, box_b):
    ca, ea = box_a['center'], box_a['extent']
    cb, eb = box_b['center'], box_b['extent']
    return max(abs(ca[i] - cb[i]) - (ea[i] + eb[i]) for i in range(3))


def validate_spatial_assembly(targets, existing, scene_kind=None):
    primitives = [t for t in targets.values() if 'primitive' in t]
    if len(primitives) >= 2:
        cylinders = [p for p in primitives if p['primitive'] == 'cylinder']
        for i, cyl in enumerate(cylinders):
            scl = [abs(float(x)) for x in cyl.get('scale', [1.0, 1.0, 1.0])]
            if scl[2] <= 0.65 * min(scl[0], scl[1]) and abs(scl[0] - scl[1]) <= 0.15:
                loc = [float(x) for x in cyl.get('location', [0.0, 0.0, 0.0])]
                has_symmetric_pair = any(
                    j != i
                    and abs(float(other.get('location', [0, 0, 0])[2]) - loc[2]) <= 5.0
                    and (abs(float(other.get('location', [0, 0, 0])[0]) + loc[0]) <= 10.0
                         or abs(float(other.get('location', [0, 0, 0])[1]) + loc[1]) <= 10.0)
                    for j, other in enumerate(cylinders)
                )
                if has_symmetric_pair:
                    rot = [float(x) for x in cyl.get('rotation', [0.0, 0.0, 0.0])]
                    local_z_up = abs(math.cos(math.radians(rot[0])) * math.cos(math.radians(rot[2])))
                    if local_z_up > 0.7:
                        raise ValueError(
                            f"Symmetric disc cylinder {cyl['label']!r} has its local Z thickness axis pointing vertically "
                            "(lying flat on the ground); set rotation:[0, 0, 90] (or [90, 0, 0]) and scale:[diameter, diameter, width] "
                            "so its circular cross-section stands upright"
                        )
    if scene_kind != 'composite_assembly':
        return
    if len(primitives) < 5:
        raise ValueError(
            'composite_assembly requires at least 5 distinct primitive parts; '
            'decompose the 3D object into structural and detail parts'
        )
    roots = [p['label'] for p in primitives if not p.get('attach_to') or p.get('attach_to') in existing]
    if len(roots) != 1:
        raise ValueError(
            'composite_assembly requires exactly one root part (without attach_to) '
            'and attach_to on all child parts'
        )
    colors = {tuple(round(float(x), 2) for x in p['color']) for p in primitives if 'color' in p}
    if len(colors) < 2:
        raise ValueError(
            'composite_assembly requires at least 2 distinct RGBA color values across parts '
            'so materials and details are visually distinguishable'
        )
    boxes = {
        p['label']: primitive_aabb(
            p['primitive'],
            p.get('location', [0, 0, 0]),
            p.get('rotation', [0, 0, 0]),
            p.get('scale', [1, 1, 1]),
        )
        for p in primitives
    }
    visited = {roots[0]}
    queue = [roots[0]]
    while queue:
        current = queue.pop(0)
        for candidate in boxes:
            if candidate not in visited and aabb_gap(boxes[current], boxes[candidate]) <= 35.0:
                visited.add(candidate)
                queue.append(candidate)
    if len(visited) < len(primitives):
        for p in primitives:
            label = p['label']
            if label not in visited:
                nearest, min_gap = min(
                    ((u, aabb_gap(boxes[label], boxes[u])) for u in visited),
                    key=lambda item: item[1],
                )
                raise ValueError(
                    f"Part {label!r} at {p.get('location')} is floating disconnected from the assembly "
                    f"(nearest connected part {nearest!r} is {min_gap:.1f} cm away); "
                    "adjust location or scale so parts touch"
                )



def observed_mesh_paths(history):
    paths = set()
    for entry in history:
        if 'preflight' in entry.get('phase', ''):
            continue
        for reply in (entry.get('result') or {}).get('commands', []):
            if reply.get('action') not in {'asset.search', 'asset.inspect'} or not reply.get('success') or reply.get('skipped'):
                continue
            data = reply.get('data') or {}
            for asset in data.get('assets', []) if reply['action'] == 'asset.search' else [data]:
                if asset.get('class') == '/Script/Engine.StaticMesh' and isinstance(asset.get('path'), str):
                    paths.add(asset['path'])
    return paths


def observed_actor_labels(history):
    labels = set()
    for entry in history:
        if 'preflight' in entry.get('phase', ''):
            continue
        for reply in (entry.get('result') or {}).get('commands', []):
            if reply.get('action') != 'level.inspect' or not reply.get('success') or reply.get('skipped'):
                continue
            for actor in (reply.get('data') or {}).get('actors', []):
                value = actor.get('label')
                if isinstance(value, str) and value and not value.startswith(('HLOD', 'LandscapeStreamingProxy', 'WorldDataLayers', 'WorldPartition')):
                    labels.add(value)
    return labels


def scene_criteria(task, commands, *, history=(), scene_kind=None):
    validate_document({'commands': commands})
    existing = observed_actor_labels(history)
    targets = {}
    for command in commands:
        action = command['action']
        args = command['arguments']
        label = args.get('actor_label')
        if (action not in SCENE_WRITES or not label or label != label.strip()
                or args.get('actor_name') or args.get('conflict_mode')
                or set(command) != {'id', 'action', 'arguments'} or any(references(args))):
            raise ValueError('Scene plan requires unconditional edits by exact actor label')
        expected = targets.setdefault(label, {'label': label})
        if action in {'level.create_primitive', 'level.spawn_actor'}:
            if len(expected) != 1:
                raise ValueError('Creation must precede edits and occur once per actor')
            if label in existing:
                raise ValueError(f'Actor label {label!r} already exists on the level; choose a unique actor_label')
            expected.update(location=[0, 0, 0], scale=[1, 1, 1])
            if action == 'level.create_primitive':
                expected['primitive'] = args['shape']
                if 'material' in args:
                    path = args['material']
                    expected['material'] = path if '.' in path else path + '.' + path.rsplit('/', 1)[-1]
                if 'color' in args:
                    expected['color'] = [round(float(x), 4) for x in args['color']]
                if 'attach_to' in args:
                    parent = args['attach_to']
                    if parent == label or (parent not in existing and (parent not in targets or len(targets[parent]) == 1)):
                        raise ValueError(f'attach_to target {parent!r} must be an existing actor or created earlier in the plan')
                    expected['attach_to'] = parent
            else:
                if args.get('level', 'current') != 'current' or args.get('asset') not in observed_mesh_paths(history):
                    raise ValueError('Placement requires a StaticMesh path returned by a successful asset read in this task')
                expected['static_mesh'] = args['asset']
                if 'tags' in args:
                    expected['tags'] = args['tags']
        elif not args.get('transform'):
            raise ValueError('Transform edit must specify at least one field')
        elif any(t.get('attach_to') == label for t in targets.values()):
            raise ValueError('Transform edit on parent actor must precede child attachment')
        expected.update(deepcopy(args.get('transform', {})))
    seen_locations = {}
    for label, expected in targets.items():
        loc = expected.get('location', [0, 0, 0])
        loc_key = tuple(round(float(v), 2) for v in loc)
        if loc_key != (0.0, 0.0, 0.0):
            if loc_key in seen_locations:
                raise ValueError(f'Distinct actors {seen_locations[loc_key]!r} and {label!r} cannot share identical location {loc}; give each part its own 3D offset')
            seen_locations[loc_key] = label
    validate_spatial_assembly(targets, existing, scene_kind=scene_kind)
    checks = [
        {'id': f'scene_{i}', 'description': 'Verify actor identity and final state',
         'command': {'id': f'scene_read_{i}', 'action': 'level.inspect',
                     'arguments': {'limit': 5000} if len(targets) > 1 else {'query': label, 'limit': 5000}},
         'path': 'actors', 'operator': 'contains', 'value': expected}
        for i, (label, expected) in enumerate(targets.items())
    ]
    missing = coverage_errors(task, checks)
    if missing:
        raise ValueError('; '.join(missing))
    # Explicit transform literals, including intermediate steps, cannot disappear.
    for match in re.finditer(r'\b(location|rotation|scale)\s*=\s*(\[[^\]\n]+\])', task, re.I):
        field, raw = match.groups()
        value = json.loads(raw)
        if not any(c['arguments'].get('transform', {}).get(field.lower()) == value for c in commands):
            raise ValueError('Plan omitted an explicit transform: ' + match.group())
    return checks
