"""Context sections and lossless evidence sharing."""
import copy
import hashlib
import json

PINNED = frozenset({'requested_evidence', 'decision_feedback', 'active_plan', 'compaction', 'task', 'criteria', 'critical_state', 'confirmed_changes', 'completed_changes',
                    'pending_proposal', 'project_conventions', 'capability_resolution', 'stage', 'phase',
                    'verification_gaps'})
PRIORITIES = {'catalog': 90, 'available_mutations': 90, 'inspection_tools': 90,
              'observations': 75, 'history': 75, 'previous_task': 70, 'recovery': 90,
              'context_extensions': 65, 'memory': 45, 'working_summary': 45,
              'workflow_skills': 50, 'tool_directory': 20, 'examples': 10}


def deduplicate_context(context):
    """Keep exact repeated evidence once, with addresses in this same message.

    References describe presentation only. They are never command arguments or
    archive lookups, and preserve the surrounding provenance and freshness.
    """
    excluded = {'catalog', 'inspection_tools', 'tool_help', 'context_extensions'}
    preferred = ('task', 'criteria', 'active_plan', 'confirmed_changes', 'requested_evidence', 'history', 'observations')
    order = [key for key in preferred if key in context]
    order.extend(key for key in context if key not in order)
    seen = {}

    def project(value, path, root=False):
        if not isinstance(value, (dict, list, str)):
            return value
        if isinstance(value, dict) and 'context_reference' in value:
            return copy.deepcopy(value)
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        eligible = len(encoded) >= 256
        digest = hashlib.sha256(encoded.encode()).digest() if eligible else None
        previous = seen.get(digest) if eligible else None
        if previous is not None and not root and not path.startswith('/criteria/'):
            return {'context_reference': previous,
                    'notice': 'Exact duplicate. Read the value at this JSON Pointer in the current context.'}
        if eligible and previous is None:
            seen[digest] = path
        if isinstance(value, dict):
            return {key: project(item, path + '/' + str(key).replace('~', '~0').replace('/', '~1'))
                    for key, item in value.items()}
        if isinstance(value, list):
            return [project(item, path + '/' + str(index)) for index, item in enumerate(value)]
        return value

    result = {}
    for key in order:
        result[key] = (copy.deepcopy(context[key]) if key in excluded else
                       project(context[key], '/' + key.replace('~', '~0').replace('/', '~1'), root=key in preferred))
    return result
