"""Keep full local evidence for validation and project relevant actors into the model budget."""
import math
import re
from collections import Counter


def project_inventory(actors, task, *, anchors=(), limit=100):
    mentions = set(re.findall(r'[\w]+', task.casefold()))
    def named(row):
        label = (row.get('label') or '').casefold()
        return bool(label) and (label in mentions or any(label.startswith(t + '_') for t in mentions))

    def location(row):
        point = (row.get('bounds') or {}).get('origin') or row.get('location')
        return point if isinstance(point, list) and len(point) == 3 and all(
            type(x) in (int, float) and math.isfinite(x) for x in point) else None

    focus = [p for p in anchors if p] or [location(r) for r in actors if named(r) and location(r)]
    focus = focus[:64] or [[0, 0, 0]]
    def rank(row):
        point = location(row)
        distance = min(math.dist(point, p) for p in focus) if point else math.inf
        return (not named(row), distance, row.get('label') or '')

    ordered = sorted(actors, key=rank)
    remaining = ordered[limit:]
    cells = Counter(tuple(math.floor(x / 2000) for x in location(row)) for row in remaining if location(row))
    return {'existing': [{k: row[k] for k in ('label', 'location', 'rotation', 'scale', 'static_mesh',
                                              'primitive', 'bounds', 'hidden') if k in row}
                         for row in ordered[:limit]],
            'inventory_total': len(actors), 'omitted_actor_count': len(remaining),
            'other_occupied_cells_2000cm': cells.most_common(64)}
