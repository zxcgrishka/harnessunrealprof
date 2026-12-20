"""Detect unchanged editor inspection loops without manufacturing native results."""
import copy

from .action_contract import is_mutating
from .control import command_key, signature


# Only editor authoring observations are eligible. Live probes, viewport captures,
# object.call and backend operations must execute even when arguments repeat.
STABLE_READS = frozenset({
    'blueprint.widget.inspect', 'blueprint.state.inspect',
    'blueprint.graph.inspect', 'blueprint.inspect', 'graph.describe',
    'graph.describe_node', 'graph.search_nodes', 'graph.search_functions',
    'object.describe', 'object.describe_functions', 'object.inspect',
    'asset.inspect', 'asset.search', 'content.list', 'material.inspect',
})


def repeated_read_evidence(commands, history, *, phase='action'):
    """Return prior-evidence references for a wholly redundant authoring batch.

    This is planning feedback, never a cached Unreal response. The caller must
    retain the referenced history for inspection. Any attempted mutation ends
    the freshness interval, including writes with an unknown or failed outcome.
    """
    if phase != 'action' or not commands or any(
            not isinstance(c, dict) or c.get('action') not in STABLE_READS for c in commands):
        return None
    keys = {command_key(c) for c in commands}
    matches = {}
    pending = {}
    for index in range(len(history) - 1, -1, -1):
        entry = history[index]
        document = entry.get('document', {})
        result = entry.get('result', {})
        if not isinstance(document, dict) or not isinstance(result, dict):
            continue
        if document.get('dry_run') or result.get('dry_run'):
            continue
        submitted = document.get('commands', [])
        if any(is_mutating(c) for c in submitted):
            break
        if result.get('success') is not True:
            if any(command_key(c) in keys for c in submitted):
                return None
            continue
        answers = {c.get('id'): c for c in result.get('commands', []) if isinstance(c, dict)}
        for command in submitted:
            if command.get('action') not in STABLE_READS:
                continue
            key = command_key(command)
            if key not in keys or key in matches:
                continue
            answer = answers.get(command.get('id'), {})
            if answer.get('success') is not True or answer.get('skipped') or 'data' not in answer:
                return None
            data = answer['data']
            if key in pending:
                if signature(data) != pending[key]['evidence_signature']:
                    return None
                matches[key] = pending[key]
                continue
            summary = {}
            if isinstance(data, dict):
                summary = {k + '_count': len(data[k]) for k in ('nodes', 'pins', 'connections', 'matches', 'assets')
                           if isinstance(data.get(k), list)}
            # Listings can change during editor indexing. Require two matching
            # snapshots and reference the more recent one.
            target = pending if command['action'] == 'content.list' else matches
            target[key] = {
                'action': command['action'], 'arguments': copy.deepcopy(command.get('arguments', {})),
                'history_index': index, 'command_id': command['id'],
                'evidence_signature': signature(data), 'summary': summary,
            }
        if keys <= matches.keys():
            return {
                'reason': 'Identical editor reads already succeeded after the last mutation.',
                'confirmed_repeat': bool(pending),
                'observations': [matches[key] for key in dict.fromkeys(command_key(c) for c in commands)],
                'next': ('Use the referenced observations and exact existing identities. Inspect a different target '
                         'or argument set for missing facts, or perform the next supported edit. '
                         'These references are previous observations, not a new Unreal response.'),
            }
    return None
