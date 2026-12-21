"""Prove coverage of explicit flat strips by unions of oriented support faces."""
import math


_EPS = 1e-9
_MAX_FRAGMENTS = 2048
_MAX_CLIPS = 100000


def _cross(a, b, p):
    return (b[0]-a[0])*(p[1]-a[1]) - (b[1]-a[1])*(p[0]-a[0])


def _area(poly):
    if len(poly) < 3:
        return 0
    origin = poly[0]
    return abs(sum(_cross(origin, a, b) for a, b in zip(poly[1:-1], poly[2:]))) / 2


def _half(poly, a, b, inside):
    result = []
    for p, q in zip(poly, poly[1:]+poly[:1]):
        dp, dq = _cross(a, b, p), _cross(a, b, q)
        ip, iq = (dp >= 0, dq >= 0) if inside else (dp <= 0, dq <= 0)
        if ip:
            result.append(p)
        if ip != iq:
            t = dp/(dp-dq)
            result.append((p[0]+t*(q[0]-p[0]), p[1]+t*(q[1]-p[1])))
    return result


def _subtract(poly, support):
    outside = []
    for a, b in zip(support, support[1:]+support[:1]):
        part = _half(poly, a, b, False)
        if len(part) >= 3 and _area(part) > _EPS:
            outside.append(part)
        poly = _half(poly, a, b, True)
        if len(poly) < 3 or _area(poly) <= _EPS:
            break
    return outside


def _offset(a, b, half):
    denominator = 1+a[0]*b[0]+a[1]*b[1]
    if denominator <= 1e-8:
        raise ValueError('Surface path reverses at a joint')
    return (-(a[1]+b[1])*half/denominator, (a[0]+b[0])*half/denominator)


def verify_surface(rule, boxes):
    """Require every point of the mitered strip to lie on a coplanar top face.

    Boxes use the spatial_checks._box representation. Callers must supply only
    verified cuboid supports selected by the rule. No sampling or extrapolation
    across gaps is used. Work limits reject unproved coverage.
    """
    points, width = rule.get('points'), rule.get('width')
    closed = rule.get('closed', False)
    if (type(closed) is not bool or not isinstance(points, list)
            or not 2 <= len(points) <= 200 or closed and len(points) < 3
            or type(width) not in (int, float) or not math.isfinite(width) or width <= 0):
        raise ValueError('Invalid surface path or width')
    if any(not isinstance(p, (list, tuple)) or len(p) != 3 or
           any(type(v) not in (int, float) or not math.isfinite(v) for v in p) for p in points):
        raise ValueError('Surface requires finite 3D points')
    z = points[0][2]
    if any(abs(p[2]-z) > _EPS for p in points):
        raise ValueError('Surface path must be horizontal')
    pairs = list(zip(points, points[1:]+points[:1])) if closed else list(zip(points, points[1:]))
    axes = []
    for a, b in pairs:
        length = math.hypot(b[0]-a[0], b[1]-a[1])
        if length <= _EPS:
            raise ValueError('Surface path contains a zero-length segment')
        axes.append(((b[0]-a[0])/length, (b[1]-a[1])/length))
    offsets = []
    for i in range(len(points)):
        if not closed and i in (0, len(points)-1):
            axis = axes[0] if i == 0 else axes[-1]
            offsets.append((-axis[1]*width/2, axis[0]*width/2))
        else:
            offsets.append(_offset(axes[i-1], axes[i % len(axes)], width/2))
    faces, raised = [], []
    if len(boxes) > 2000:
        raise ValueError('Surface support limit exceeded')
    for label, box in boxes.items():
        center, basis, extent = box[:3]
        if any(not math.isfinite(v) for seq in (center, extent, *basis) for v in seq):
            raise ValueError('Nonfinite support box')
        if any(v < 0 for v in extent):
            raise ValueError('Negative support extent')
        if abs(abs(basis[2][2])-1) > _EPS:
            raise ValueError('Surface requires horizontal supports: ' + label)
        if center[2]+extent[2] < z-1e-5:
            continue
        face = [(center[0]+sx*extent[0]*basis[0][0]+sy*extent[1]*basis[1][0],
                 center[1]+sx*extent[0]*basis[0][1]+sy*extent[1]*basis[1][1])
                for sx, sy in ((-1,-1),(1,-1),(1,1),(-1,1))]
        if _cross(face[0], face[1], face[2]) < 0:
            face.reverse()
        if center[2]+extent[2] > z+1e-5:
            raised.append((label, face))
        else:
            faces.append(face)
    clips = 0
    for i, (a, b) in enumerate(pairs):
        start, end = offsets[i], offsets[(i+1) % len(points)]
        quad = [(a[0]-start[0], a[1]-start[1]), (b[0]-end[0], b[1]-end[1]),
                (b[0]+end[0], b[1]+end[1]), (a[0]+start[0], a[1]+start[1])]
        if any(_cross(quad[j], quad[(j+1)%4], quad[(j+2)%4]) <= _EPS for j in range(4)):
            raise ValueError('Surface segment folds at a joint')
        remaining = [quad]
        for face in faces:
            next_parts = []
            for part in remaining:
                clips += 1
                if clips > _MAX_CLIPS:
                    raise ValueError('Surface proof complexity limit exceeded')
                next_parts.extend(_subtract(part, face))
                if len(next_parts) > _MAX_FRAGMENTS:
                    raise ValueError('Surface proof fragment limit exceeded')
            remaining = next_parts
            if not remaining:
                break
        if remaining:
            raise ValueError('Surface segment %d has uncovered area at Z=%g' % (i+1, z))
        # A second overlapping slab can completely hide an elevated joint
        # from a coverage-only proof. Check the entire strip, including miters.
        for label, face in raised:
            part = quad
            for u, v in zip(face, face[1:]+face[:1]):
                part = _half(part, u, v, True)
                if not part:
                    break
            if _area(part) > _EPS:
                raise ValueError(f'{label} protrudes above surface segment {i+1} at Z={z:g}')
