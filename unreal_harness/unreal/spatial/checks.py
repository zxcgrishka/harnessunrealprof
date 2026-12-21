"""Deterministic spatial constraints in centimeters and Unreal Euler degrees.

Overlap and clearance use oriented bounding boxes. Curved primitives are
conservatively enclosed by boxes, so a failed overlap check needs inspection.
No constraint establishes runtime collision or gameplay reachability.
"""
import fnmatch
import itertools
import math

from ..contracts.action_contract import obj, arr, check
from .precision import angular_error, exceeds, outside


OBSERVABLES = {
    'hidden': {'type': 'boolean'},
    'collision.actor_enabled': {'type': 'boolean'},
    'collision.enabled': {'enum': ['NO_COLLISION', 'QUERY_ONLY', 'PHYSICS_ONLY', 'QUERY_AND_PHYSICS']},
    'collision.pawn_response': {'enum': ['BLOCK', 'IGNORE', 'OVERLAP']},
}


def constraints_schema():
    number = {'type': 'number', 'minimum': 0}
    vector = arr({'type': 'number'}, 3, 3)
    positive = arr(number, 3, 3)
    labels = arr({'type': 'string', 'minLength': 1}, 1, 200)
    labels['description'] = 'Exact labels or glob patterns such as Column_*. Patterns expand in scene order. No duplicates.'
    definitions = [
        ('count', {'minimum': {'type': 'integer', 'minimum': 0}, 'maximum': {'type': 'integer', 'minimum': 0}}, []),
        ('size', {'minimum': positive, 'maximum': positive}, []),
        ('orientation', {'rotation': vector, 'tolerance': number}, ['rotation']),
        ('distance', {'minimum': number, 'maximum': number}, []),
        ('no_overlap', {'tolerance': number}, []),
        ('connected', {'closed': {'type': 'boolean'}, 'tolerance': number}, []),
        ('clearance', {'start': vector, 'end': vector, 'width': number, 'height': number}, ['start', 'end', 'width', 'height']),
        ('surface', {'points': arr(vector, 2, 200), 'width': {'type': 'number', 'exclusiveMinimum': 0},
                     'closed': {'type': 'boolean'}}, ['points', 'width', 'closed']),
        ('observed', {'properties': dict(obj(OBSERVABLES, []), minProperties=1)}, ['properties']),
    ]
    variants = []
    for kind, fields, required in definitions:
        schema = obj({'kind': {'const': kind}, 'labels': labels, **fields}, ['kind', 'labels', *required])
        if kind in {'count', 'size', 'distance'}:
            schema['anyOf'] = [{'required': ['minimum']}, {'required': ['maximum']}]
        variants.append(schema)
    # Distinct constant kinds make the alternatives disjoint. The validator
    # can now report the selected variant's fields instead of unrelated errors.
    return arr({'anyOf': variants}, 0, 100)


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _sub(a, b):
    return tuple(x - y for x, y in zip(a, b))


def _cross(a, b):
    return (a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0])


def _axes(rotation):
    # Unreal pitch, yaw, roll. Columns of the native yaw/pitch/roll matrix.
    p, y, r = map(math.radians, rotation)
    cp, sp, cy, sy, cr, sr = math.cos(p), math.sin(p), math.cos(y), math.sin(y), math.cos(r), math.sin(r)
    return ((cp*cy, cp*sy, sp),
            (sr*sp*cy-cr*sy, sr*sp*sy+cr*cy, -sr*cp),
            (-(cr*sp*cy+sr*sy), cy*sr-cr*sp*sy, cr*cp))


def _vector(value, default):
    value = default if value is None else value
    if not isinstance(value, (list, tuple)) or len(value) != 3 or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in value):
        raise ValueError('Expected finite 3D vector')
    return tuple(value)


def _box(record, native):
    transform = record if native else record.get('transform', {})
    if native and any(key not in record for key in ('location', 'rotation', 'scale')):
        raise ValueError('Native transform is incomplete')
    position = _vector(transform.get('location'), (0, 0, 0))
    rotation = _vector(transform.get('rotation'), (0, 0, 0))
    scale = _vector(transform.get('scale'), (1, 1, 1))
    # Stock primitives are 100 cm. Native world bounds are used for other meshes.
    mesh = record.get('static_mesh', '') if native else ''
    shape = record.get('shape') if not native else (mesh.rsplit('/', 1)[-1].split('.')[0].lower() if mesh else None)
    if shape in {'cube', 'sphere', 'cylinder', 'cone', 'plane'}:
        dimensions = tuple(abs(v) * 100 for v in scale)
        if shape == 'plane':
            dimensions = dimensions[:2] + (0.0,)
        return position, _axes(rotation), tuple(v / 2 for v in dimensions), dimensions, rotation
    bounds = record.get('bounds') if native else None
    if not bounds or not isinstance(bounds, dict):
        raise ValueError('No verified primitive dimensions or native bounds')
    center = _vector(bounds.get('origin'), position)
    extent = _vector(bounds.get('extent'), None)
    if any(v < 0 for v in extent):
        raise ValueError('Negative bounds extent')
    return center, _axes((0, 0, 0)), extent, tuple(2*v for v in extent), rotation


def _separation(a, b):
    """Largest signed separating-axis gap. Negative values mean overlap."""
    axes = list(a[1]) + list(b[1]) + [_cross(x, y) for x in a[1] for y in b[1]]
    delta = _sub(b[0], a[0])
    gaps = []
    for axis in axes:
        length = math.sqrt(_dot(axis, axis))
        if length < 1e-10:
            continue
        axis = tuple(v / length for v in axis)
        ra = sum(e * abs(_dot(v, axis)) for e, v in zip(a[2], a[1]))
        rb = sum(e * abs(_dot(v, axis)) for e, v in zip(b[2], b[1]))
        gaps.append(abs(_dot(delta, axis)) - ra - rb)
    return max(gaps)


def check_geometry(commands, constraints, actors=None, *, existing=(), resolved=None):
    """Return errors for planned primitives or fresh, complete actor records.

    Supplying actors selects native verification exclusively. Missing actors
    never fall back to the intended command. Ordered patterns support series.
    """
    errors = []
    try:
        check(constraints, constraints_schema(), 'spatial_constraints', allow_refs=False)
        def finite(value):
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError('Nonfinite constraint value')
            if isinstance(value, dict):
                for child in value.values():
                    finite(child)
            elif isinstance(value, list):
                for child in value:
                    finite(child)
        finite(constraints)
    except ValueError as exc:
        return [str(exc)]
    native = actors is not None
    records = actors if native else [c.get('arguments', {}) for c in commands if c.get('action') == 'level.create_primitive']
    by_label = {}
    for record in records:
        label = record.get('label') if native else record.get('actor_label')
        if label:
            by_label.setdefault(label, []).append(record)
    external = {}
    for record in existing:
        label = record.get('label')
        if label and label not in by_label:
            external.setdefault(label, []).append(record)
    for index, rule in enumerate(constraints):
        prefix = 'Spatial constraint %d (%s)' % (index + 1, rule['kind'])
        try:
            selected = []
            for pattern in rule['labels']:
                matches = [label for label in by_label if fnmatch.fnmatchcase(label, pattern)]
                matches.extend(label for label in external if fnmatch.fnmatchcase(label, pattern))
                if not matches:
                    raise ValueError('Missing labels for ' + pattern)
                for label in matches:
                    if label in selected or len(by_label.get(label) or external[label]) != 1:
                        raise ValueError('Duplicate or ambiguous label ' + label)
                    selected.append(label)
            kind = rule['kind']
            if resolved is not None:
                for label in selected:
                    resolved[label] = (by_label.get(label) or external[label])[0]
            if kind == 'observed':
                if not rule['properties']:
                    raise ValueError('Specify at least one observable property')
                if not native:
                    raise ValueError('Observed properties require native inspection')
                for label in selected:
                    for field, expected in rule['properties'].items():
                        value = (by_label.get(label) or external[label])[0]
                        for key in field.split('.'):
                            value = value.get(key) if isinstance(value, dict) else None
                        if value is None:
                            raise ValueError('Unavailable observation: ' + label + '.' + field)
                        if type(value) is not type(expected) or value != expected:
                            raise ValueError(f'{label}.{field}: expected {expected}, observed {value}')
                continue
            if not any(label in by_label for label in selected) and kind != 'clearance':
                raise ValueError('Constraint must include a layout object')
            lo, hi = rule.get('minimum'), rule.get('maximum')
            if kind in {'count', 'size', 'distance'} and lo is None and hi is None:
                raise ValueError('Specify at least one measurable bound')
            if lo is not None and hi is not None and (any(a > b for a, b in zip(lo, hi)) if isinstance(lo, list) else lo > hi):
                raise ValueError('Minimum exceeds maximum')
            if kind == 'count':
                if (lo is not None and len(selected) < lo) or (hi is not None and len(selected) > hi):
                    raise ValueError('Selected count is %d' % len(selected))
                continue
            boxes = [_box(by_label[label][0], native) if label in by_label else _box(external[label][0], True)
                     for label in selected]
            tolerance = rule.get('tolerance', 0.1)
            if kind == 'surface':
                from .surface import verify_surface
                for label in selected:
                    row = (by_label.get(label) or external[label])[0]
                    if row.get('primitive' if native or label in external else 'shape') != 'cube':
                        raise ValueError('Surface support must be a verified cube: ' + label)
                verify_surface(rule, dict(zip(selected, boxes)))
            elif kind == 'size':
                for label, box in zip(selected, boxes):
                    if any(outside(v, lo[i] if lo else None, hi[i] if hi else None) for i, v in enumerate(box[3])):
                        raise ValueError(f'Dimensions outside limits for {label}: {box[3]} vs {lo}..{hi}')
            elif kind == 'orientation':
                for label, box in zip(selected, boxes):
                    if any(exceeds(angular_error(a, b), tolerance) for a, b in zip(box[4], rule['rotation'])):
                        raise ValueError('Unexpected orientation for ' + label)
            elif kind in {'distance', 'no_overlap'}:
                if len(boxes) < 2:
                    raise ValueError('At least two objects required')
                for i, j in itertools.combinations(range(len(boxes)), 2):
                    if kind == 'distance':
                        distance = math.sqrt(sum(v*v for v in _sub(boxes[i][0], boxes[j][0])))
                        failed = outside(distance, lo, hi)
                    else:
                        failed = exceeds(-_separation(boxes[i], boxes[j]), tolerance)
                    if failed:
                        raise ValueError('Invalid %s between %s and %s' % (kind, selected[i], selected[j]))
            elif kind == 'connected':
                if len(boxes) < (3 if rule.get('closed') else 2):
                    raise ValueError('Insufficient objects for ordered connection')
                pairs = list(zip(range(len(boxes)-1), range(1, len(boxes))))
                if rule.get('closed'):
                    pairs.append((len(boxes)-1, 0))
                for i, j in pairs:
                    if exceeds(_separation(boxes[i], boxes[j]), tolerance):
                        raise ValueError('Gap between %s and %s' % (selected[i], selected[j]))
            elif kind == 'clearance':
                start, end = rule['start'], rule['end']
                delta = _sub(end, start)
                if abs(delta[2]) > 1e-6:
                    raise ValueError('Clearance corridor must be horizontal')
                length = math.hypot(delta[0], delta[1])
                if length <= 0 or rule['width'] <= 0 or rule['height'] <= 0:
                    raise ValueError('Clearance dimensions must be positive')
                center = tuple((a+b)/2 for a, b in zip(start, end))
                corridor = (center, _axes((0, math.degrees(math.atan2(delta[1], delta[0])), 0)),
                            (length/2, rule['width']/2, rule['height']/2))
                for label, box in zip(selected, boxes):
                    if exceeds(-_separation(corridor, box), 1e-6):
                        raise ValueError('Clearance blocked by ' + label +
                                         '; start/end Z is the corridor center, bottom Z=%g' % (center[2] - rule['height']/2))
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(prefix + ': ' + str(exc))
    return errors
