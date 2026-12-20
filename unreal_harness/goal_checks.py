"""Independent scene relationships extracted from explicit user requirements.

Supported bridge requests name two supports. Evidence comes from fresh native
bounds, independently of the proposed transforms and model acceptance values.
"""
import math
import re


def scene_requirement(task):
    if not isinstance(task, str) or not re.search(r'\b(?:bridges?|мост(?:а|у|ом|е|ы|ов|ам|ами|ах)?)\b', task, re.I):
        return None
    label = r'[\w./:-]+'
    match = re.search(r'(?:between|между)\s+["\'«]?(' + label + r')["\'»]?\s+(?:and|и)\s+["\'«]?(' + label + r')', task, re.I)
    if not match and re.search(r'\bplace\b|размест\w*', task, re.I) and not re.search(r'\bacross\b|через|между|between', task, re.I):
        return None
    if not match:
        return {'kind': 'bridge', 'supports': None}
    supports = [s.rstrip('.') for s in match.groups()]
    name = re.search(r'(?:named|called|с\s+именем|назови|метк\w*)\s+["\'«]?(' + label + ')', task, re.I)
    return {'kind': 'bridge', 'supports': supports, 'bridge_label': name[1].rstrip('.') if name else None}


def goal_probes(task):
    if not scene_requirement(task):
        return []
    return [{'id': 'host_goal_probe', 'description': 'Read native bounds to verify requested bridge span',
             'command': {'id': 'host_goal_read', 'action': 'level.inspect', 'arguments': {'limit': 5000}},
             'path': 'actors', 'operator': 'present'}]


def _bounds(actor):
    bounds = actor.get('bounds') or {}
    origin, extent = bounds.get('origin'), bounds.get('extent')
    if not all(isinstance(v, list) and len(v) == 3 and all(type(x) in (int, float) and math.isfinite(x) for x in v)
               for v in (origin, extent)) or any(x < 0 for x in extent):
        return None
    return origin, extent


def _overlap(a, b, axis, tolerance=1):
    return abs(a[0][axis] - b[0][axis]) <= a[1][axis] + b[1][axis] + tolerance


def span_chain(program):
    spans = [r for r in program['constraints'] if r['kind'] == 'connected'
             and not r.get('closed') and len(r['labels']) >= 3
             and not any(ch in r['labels'][0]+r['labels'][-1] for ch in '*?[')]
    return spans[0]['labels'] if len(spans) == 1 else None


def verify_goal(task, responses, history=(), *, program=None):
    requirement = scene_requirement(task)
    if not requirement:
        return []
    actors, complete = [], False
    for response in responses:
        if response.get('success') is not True:
            continue
        for command in response.get('commands', []):
            if command.get('action') not in (None, 'level.inspect') or command.get('success') is not True or command.get('skipped'):
                continue
            data = command.get('data') or {}
            if isinstance(data.get('actors'), list) and data.get('truncated') is False:
                actors, complete = data['actors'], True
    error = None
    # An ordered connected chain declares its two end supports explicitly.
    # Resolve them only when the user has left the choice to the plan.
    if not requirement['supports'] and program:
        labels = span_chain(program)
        if labels:
            import fnmatch
            requirement.update(supports=[labels[0], labels[-1]],
                               deck_labels=[a['label'] for a in actors if a.get('label')
                                            and any(fnmatch.fnmatchcase(a['label'], p) for p in labels[1:-1])])
    if not requirement['supports']:
        error = 'Bridge supports must be identified in the user goal before geometric acceptance'
    elif not complete:
        error = 'Complete fresh level bounds are required for the bridge span'
    else:
        selected = [[a for a in actors if a.get('label') == label or a.get('path') == label]
                    for label in requirement['supports']]
        if any(len(items) != 1 or not _bounds(items[0]) for items in selected):
            error = 'Each bridge support must resolve uniquely with native bounds'
        else:
            supports = [_bounds(items[0]) for items in selected]
            axis = max((0, 1), key=lambda i: abs(supports[0][0][i] - supports[1][0][i]))
            transverse = 1 - axis
            supports.sort(key=lambda b: b[0][axis])
            left = supports[0][0][axis] + supports[0][1][axis]
            right = supports[1][0][axis] - supports[1][1][axis]
            label = requirement.get('bridge_label')
            candidates = [a for a in actors if a not in [items[0] for items in selected]
                          and (a.get('label') in requirement['deck_labels'] if 'deck_labels' in requirement
                               else a.get('label') == label if label else bool(re.search(r'bridge|мост|deck|прол[её]т', a.get('label', ''), re.I)))]
            spans = []
            for actor in candidates:
                bounds = _bounds(actor)
                if bounds and all(_overlap(bounds, s, transverse) and _overlap(bounds, s, 2) for s in supports):
                    spans.append((bounds[0][axis] - bounds[1][axis], bounds[0][axis] + bounds[1][axis]))
            covered = left
            for start, end in sorted(spans):
                if start <= covered + 1:
                    covered = max(covered, end)
            if right <= left:
                error = 'Support bounds do not define a positive gap'
            elif covered < right - 1:
                error = 'Bridge geometry does not continuously span both supports at their height and width'
    return [{'id': 'host_goal_bridge', 'host_requirement': 'scene_goal',
             'description': 'Native bridge bounds continuously span the requested supports',
             'success': error is None, 'expected': requirement,
             **({'error': error} if error else {})}]
