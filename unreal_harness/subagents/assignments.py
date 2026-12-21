"""Validate ownership and resource limits before launching reviewers."""
import copy
import math


def normalize(assignments):
    if not isinstance(assignments, list) or not 1 <= len(assignments) <= 4:
        raise ValueError('Expected one to four review assignments')
    normalized, owners, conflicts, names = [], {}, [], set()
    for original in assignments:
        if not isinstance(original, dict) or set(original) - {'worker_id', 'ownership', 'timeout_seconds', 'max_output_chars'}:
            raise ValueError('Invalid assignment fields')
        assignment = copy.deepcopy(original)
        name, resources = assignment.get('worker_id'), assignment.get('ownership')
        if not isinstance(name, str) or not name.strip() or len(name) > 64 or name in names:
            raise ValueError('Worker IDs must be unique nonempty strings')
        names.add(name)
        if not isinstance(resources, list) or not 1 <= len(resources) <= 32 or any(not isinstance(r, str) or not r.strip() or len(r) > 512 for r in resources) or len(set(resources)) != len(resources):
            raise ValueError('Ownership requires unique exact resource identities')
        timeout = assignment.setdefault('timeout_seconds', 30)
        limit = assignment.setdefault('max_output_chars', 8192)
        if type(timeout) not in (float, int) or not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise ValueError('Reviewer timeout must be positive and at most 60 seconds')
        if type(limit) is not int or not 256 <= limit <= 65536:
            raise ValueError('Reviewer output budget must be 256 to 65536 characters')
        for resource in resources:
            if resource in owners:
                conflicts.append({'resource': resource, 'workers': [owners[resource], name], 'reason': 'overlapping_ownership'})
            owners[resource] = name
        normalized.append(assignment)
    return normalized, conflicts
