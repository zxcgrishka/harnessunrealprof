"""Phase-aware checks shared by planning, editor inspection and disk reload."""
from ..spatial.checks import check_geometry, _axes, _vector
from ..spatial.surface import verify_surface


def require_inspection_support(catalog, rules, evidence):
    """Reject unverifiable plans before submitting any scene mutations."""
    schema = next((a.get('result_schema', {}) for a in catalog if a['name'] == 'level.inspect'), {})
    actor = schema.get('properties', {}).get('actors', {}).get('items', {})
    fields = {field for r in rules if r['kind'] == 'observed' for field in r['properties']}
    if any(item['kind'] == 'collision_surface' for item in evidence):
        fields.update(('collision.boxes', 'collision.effective_trace_flag', 'collision.actor_enabled', 'collision.enabled'))
    for field in sorted(fields):
        node = actor
        for key in field.split('.'):
            node = node.get('properties', {}).get(key, {})
        if not node:
            raise ValueError(f'Installed level.inspect cannot report {field}. Close Unreal and run /install '
                             'before building this scene.')


def _collision_boxes(rows):
    """Transform local simple collision into the same world frame as the layout."""
    boxes = {}
    for label, row in rows.items():
        collision = row.get('collision') or {}
        shapes = collision.get('boxes')
        flag = collision.get('trace_flag')
        effective = collision.get('effective_trace_flag', flag if flag != 'CTF_USE_DEFAULT' else None)
        if (not isinstance(shapes, list) or not shapes
                or collision.get('simple_collision_count', len(shapes)) != len(shapes)
                or effective not in ('CTF_USE_SIMPLE_AND_COMPLEX', 'CTF_USE_SIMPLE_AS_COMPLEX')):
            raise ValueError('Unavailable observation: complete simple box collision for ' + label)
        if collision.get('actor_enabled') is not True or collision.get('enabled') not in (
                'QUERY_ONLY', 'QUERY_AND_PHYSICS') or collision.get('pawn_response') != 'BLOCK':
            raise ValueError('No blocking query collision on ' + label)
        origin = _vector(row.get('location'), None)
        basis = _axes(_vector(row.get('rotation'), None))
        scale = _vector(row.get('scale'), None)
        for index, shape in enumerate(shapes):
            if not isinstance(shape, dict):
                raise ValueError('Invalid collision shape for ' + label)
            center = _vector(shape.get('center'), None)
            size = _vector(shape.get('size'), None)
            rotation = _vector(shape.get('rotation'), None)
            if min(size) <= 0 or min(scale) <= 0:
                raise ValueError('Invalid collision dimensions for ' + label)
            def rotate(v):
                return tuple(sum(v[j]*basis[j][i] for j in range(3)) for i in range(3))
            offset = rotate(tuple(c*s for c, s in zip(center, scale)))
            position = tuple(a+b for a, b in zip(origin, offset))
            scaled_axes = [tuple(a*s for a, s in zip(axis, scale)) for axis in _axes(rotation)]
            lengths = [sum(a*a for a in axis)**0.5 for axis in scaled_axes]
            local_axes = [tuple(a/length for a in axis) for axis, length in zip(scaled_axes, lengths)]
            if any(abs(sum(a*b for a, b in zip(local_axes[i], local_axes[j]))) > 1e-8
                   for i in range(3) for j in range(i)):
                raise ValueError('Unavailable observation: sheared collision box for ' + label)
            axes = tuple(rotate(axis) for axis in local_axes)
            boxes[f'{label}[{index}]'] = (position, axes, tuple(v*s/2 for v, s in zip(size, lengths)))
    return boxes


def evaluate_scene(commands, rules, phase, *, actors=None, existing=()):
    if phase not in ('design', 'as_built', 'reopened') or (phase == 'design') != (actors is None):
        raise ValueError('Scene evidence does not match verification phase')
    results, surfaces, blocking = [], [], set()
    for index, rule in enumerate(rules, 1):
        observed = rule['kind'] == 'observed'
        pending = observed and phase == 'design'
        entry = {'id': f'rule_{index}', 'kind': rule['kind'], 'phase': phase,
                 'first_check': 'as_built' if observed else 'design'}
        # Resolve selectors before any writes even when property values are not yet observable.
        probe = {'kind': 'count', 'labels': rule['labels'], 'minimum': 1} if pending else rule
        selected = {}
        errors = check_geometry(commands, [probe], actors, existing=existing, resolved=selected)
        if observed and rule['properties'].get('collision.pawn_response') == 'BLOCK':
            blocking.update(selected)
        if rule['kind'] == 'surface' and not errors:
            surfaces.append((entry['id'], rule, selected))
            entry['proof'] = 'Full strip including mitered joints; coverage and no raised selected supports'
        if pending and not rule['properties']:
            errors.append('Empty property check')
        if errors:
            entry['reason'] = errors[0].split('): ', 1)[-1]
            entry['status'] = 'unavailable' if 'Unavailable observation:' in errors[0] else 'failed'
        else:
            entry['status'] = 'pending' if pending else 'passed'
        results.append(entry)
    # Compose obligations by resolved actor identity, independent of rule order,
    # label patterns, task language or the number of supporting objects.
    for key, rule, rows in surfaces:
        if not blocking.intersection(rows):
            continue
        missing = rows.keys() - blocking
        if missing:
            results.append({'id': key + '_coverage', 'kind': 'collision_coverage', 'phase': phase,
                            'first_check': 'design', 'status': 'failed',
                            'reason': 'Partial blocking surface. Add observed collision.pawn_response BLOCK for '
                                      + ', '.join(sorted(missing)[:10])})
            continue
        entry = {'id': key + '_collision', 'kind': 'collision_surface', 'phase': phase,
                 'first_check': 'as_built', 'status': 'pending',
                 'proof': 'Check native blocking boxes for full coverage and no protrusions above '
                          'the specified surface across its entire width and all joints, including on reload.'}
        if actors is not None:
            try:
                verify_surface(rule, _collision_boxes(rows))
                entry['status'] = 'passed'
            except ValueError as exc:
                entry['reason'] = str(exc)
                entry['status'] = 'unavailable' if str(exc).startswith('Unavailable observation:') else 'failed'
        results.append(entry)
    return results


def require_phase(results):
    problems = [f"{r['id']} ({r['kind']}): {r.get('reason', r['status'])}" for r in results
                if r['status'] != 'passed' and not (r['status'] == 'pending' and r['phase'] == 'design')]
    if problems:
        raise ValueError('Invalid layout: ' + '; '.join(problems[:5]))
