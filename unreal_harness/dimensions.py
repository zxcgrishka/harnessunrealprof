"""Independent checks for explicit primitive dimensions in user requests.

Conversions use Unreal centimeters and native bounds, never model-written criteria.
The extractor deliberately covers explicit primitive requests; unrecognized prose
produces no constraints rather than guessed dimensions.
"""
import math
import re
from copy import deepcopy

_NUMBER = r"(?:\d+(?:\.\d+)?)"
_UNIT = r"(?:сантиметр\w*|метр\w*|centimet(?:er|re)s?|met(?:er|re)s?|см|cm|м|m)"
_QUANTITY = re.compile(r"(?P<values>" + _NUMBER + r"(?:\s*(?:,|и|and)\s*" + _NUMBER + r")*)\s*(?P<unit>" + _UNIT + r")(?!\w)", re.I)
_SHAPES = [('cylinder', r'цилиндр|cylinder'), ('sphere', r'сфер|шар\w*|sphere'), ('cube', r'куб\w*|cube')]


def _values(text, kind):
    match = re.search(kind + r'(?:\s+(?:каждого\s+(?:уровня|цилиндра)|each(?:\s+(?:tier|cylinder))?))?\s*[:=]?\s*', text, re.I)
    if not match:
        return None
    quantity = _QUANTITY.match(text, match.end())
    if not quantity:
        return None
    numbers = [float(x) for x in re.findall(_NUMBER, quantity['values'])]
    unit = quantity['unit'].lower()
    factor = 1 if unit.startswith(('см', 'cm', 'сантиметр', 'centimet')) else 100
    return [v * factor for v in numbers] if all(math.isfinite(v) and v > 0 for v in numbers) else None


def extract_dimensions(task):
    """Return explicit primitive requirements in centimeters, or None."""
    if not isinstance(task, str):
        return None
    # Decimal commas have no following space; comma-separated lists use spaces.
    task = re.sub(r'(?<=\d),(?=\d)', '.', task)
    # Clarifications can contain actor Z values; only dimension phrases count.
    shapes = [shape for shape, expression in _SHAPES if re.search(expression, task, re.I)]
    if len(shapes) != 1:
        return None
    shape = shapes[0]
    diameters = _values(task, r'(?:диаметр\w*|diameter(?:s)?)') if shape != 'cube' else None
    heights = _values(task, r'(?:высот(?:ой|а|у|ы)|height(?:s)?(?:\s+of)?|tall)')
    edges = _values(task, r'(?:сторон(?:ой|а|ы)|ребр(?:ом|о)|side(?:s)?(?:\s+of)?|edge(?:s)?(?:\s+of)?)') if shape == 'cube' else None
    values = diameters if shape != 'cube' else edges
    if not values:
        return None
    if shape == 'cylinder' and not heights:
        return None
    if shape == 'cylinder' and len(heights) not in (1, len(values)):
        return None
    if shape == 'cylinder':
        dims = [[d, d, heights[i if len(heights) > 1 else 0]] for i, d in enumerate(values)]
    else:
        dims = [[d, d, d] for d in values]
    count_match = re.search(r'\b(\d+)\s+(?:cylinders?|spheres?|cubes?|цилиндр\w*|сфер\w*|куб\w*)', task, re.I)
    if len(dims) == 1 and count_match:
        count = int(count_match[1])
        if not 1 <= count <= 200:
            return None
        dims *= count
    prefix = re.search(r'(?i:\b(?:prefix|префикс(?:ом|а)?))\s*[:=]?\s*[`\"\'«]?([A-Za-z][A-Za-z0-9_]*)', task)
    label = re.search(r'(?i:\b(?:actor_label|label|named|назови|имя|метка))\s*[:=]?\s*[`\"\'«]?([A-Za-z][A-Za-z0-9_]*)', task)
    return {'shape': shape, 'dimensions_cm': dims, 'prefix': prefix[1] if prefix else None,
            'label': label[1] if label else None, 'source': 'user_request', 'units': 'cm'}


def _actor_records(history):
    records = {}
    for entry in history:
        if 'preflight' in entry.get('phase', ''):
            continue
        for response in (entry.get('result') or {}).get('commands', []):
            if response.get('success') is not True or response.get('action') != 'level.inspect':
                continue
            for actor in (response.get('data') or {}).get('actors', []):
                if actor.get('label'):
                    records[actor['label']] = deepcopy(actor)
    return records


def _writes(commands, history):
    previous = [c for h in history if h.get('phase') == 'action' and h.get('result', {}).get('success')
                for c in h.get('document', {}).get('commands', [])]
    return previous + list(commands)


def _targets(requirement, commands, history):
    labels = set()
    for command in _writes(commands, history):
        if command.get('action') in {'level.create_primitive', 'level.set_actor_transform', 'level.spawn_actor'}:
            label = command.get('arguments', {}).get('actor_label')
            if isinstance(label, str):
                labels.add(label)
    if requirement['label']:
        labels.add(requirement['label'])
    return labels


def _matching(actor, requirement, labels):
    label = actor.get('label')
    if requirement['label']:
        return label == requirement['label']
    if requirement['prefix']:
        return isinstance(label, str) and label.startswith(requirement['prefix'])
    return label in labels


def _close(left, right):
    return all(math.isclose(a, b, rel_tol=0.001, abs_tol=0.1) for a, b in zip(left, right))


def _native_shape(actor):
    shape = actor.get('primitive')
    if shape:
        return shape
    source = actor.get('static_mesh', '').split('.')[0]
    for primitive in ('cylinder', 'sphere', 'cube'):
        if source == '/Engine/BasicShapes/' + primitive.capitalize():
            return primitive
    return None


def _vector(value):
    return (isinstance(value, list) and len(value) == 3
            and all(type(v) in (int, float) and math.isfinite(v) for v in value))


def _bounds_dimensions(actor):
    extent = actor.get('bounds', {}).get('extent')
    if not (isinstance(extent, list) and len(extent) == 3
            and all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in extent)):
        return None
    return [v * 2 for v in extent]


def validate_dimension_plan(task, commands, history=()):
    """Reject explicit dimensional mismatches before primitive writes.

    Partial batches may build any requested tier. Final verification checks the
    entire multiset and catches missing tiers or duplicated sizes.
    """
    requirement = extract_dimensions(task)
    if not requirement:
        return []
    labels = _targets(requirement, commands, history)
    actors = _actor_records(history)
    errors = []
    for command in commands:
        action, args = command.get('action'), command.get('arguments', {})
        if action not in {'level.create_primitive', 'level.set_actor_transform'}:
            continue
        label = args.get('actor_label')
        if not _matching({'label': label}, requirement, labels):
            continue
        transform = args.get('transform', {})
        if not isinstance(transform, dict) or any(isinstance(v, dict) for v in transform.values()):
            continue
        if action == 'level.create_primitive':
            if args.get('shape') != requirement['shape']:
                errors.append(f'{label}: required {requirement["shape"]}, got {args.get("shape")}')
                continue
            scale = transform.get('scale', [1, 1, 1])
            rotation = transform.get('rotation', [0, 0, 0])
            dimensions = [100 * abs(v) for v in scale] if _vector(scale) else None
        else:
            if 'scale' not in transform:
                continue
            actor = actors.get(label, {})
            rotation = transform.get('rotation', actor.get('rotation', [0, 0, 0]))
            old = actor.get('scale')
            bounds = _bounds_dimensions(actor)
            scale = transform['scale']
            dimensions = ([bounds[i] * abs(scale[i] / old[i]) for i in range(3)]
                          if bounds and _vector(old) and all(old) and _vector(scale) else None)
        if rotation != [0, 0, 0]:
            # World bounds cannot be equated to local dimensions of rotated parts.
            continue
        if dimensions and not any(_close(dimensions, allowed) for allowed in requirement['dimensions_cm']):
            errors.append(f'{label}: planned dimensions {dimensions} cm do not match requested {requirement["dimensions_cm"]} cm')
    return errors


def dimension_probes(task, commands=(), history=()):
    requirement = extract_dimensions(task)
    if not requirement:
        return []
    labels = _targets(requirement, commands, history)
    if not labels and not requirement['prefix']:
        return []
    arguments = {'limit': 5000}
    if requirement['prefix']:
        arguments['query'] = requirement['prefix']
    elif len(labels) == 1:
        arguments['actor_label'] = next(iter(labels))
    return [{'id': 'host_dimensions_probe', 'description': 'Read native bounds for independently parsed user dimensions',
             'command': {'id': 'host_dimensions_read', 'action': 'level.inspect', 'arguments': arguments},
             'path': 'actors', 'operator': 'present'}]


def verify_dimensions(task, responses, history=(), commands=()):
    requirement = extract_dimensions(task)
    if not requirement:
        return []
    labels = _targets(requirement, commands, history)
    if not labels and not requirement['prefix']:
        return []
    actors = {}
    truncated = False
    duplicate = False
    for response in responses:
        for command in response.get('commands', []):
            if command.get('action') not in (None, 'level.inspect') or command.get('success') is not True:
                continue
            data = command.get('data') or {}
            if 'actors' not in data:
                continue
            truncated = truncated or data.get('truncated', False)
            seen = set()
            for actor in data['actors']:
                if _matching(actor, requirement, labels):
                    label = actor.get('label')
                    duplicate = duplicate or label in seen
                    seen.add(label)
                    actors[label] = actor
    expected = sorted(requirement['dimensions_cm'])
    actual = []
    for actor in actors.values():
        dimensions = _bounds_dimensions(actor)
        if dimensions and _native_shape(actor) == requirement['shape']:
            actual.append(dimensions)
    actual.sort()
    success = (not truncated and not duplicate and len(actors) == len(expected) and len(actual) == len(expected)
               and all(_close(a, b) for a, b in zip(actual, expected)))
    return [{'id': 'host_dimensions', 'host_requirement': 'dimensions', 'success': success,
             'description': 'Native world bounds match explicit user dimensions in centimeters',
             'expected': expected, 'actual': actual,
             **({} if success else {'error': 'Native dimensions do not match the original request or evidence is incomplete'})}]
