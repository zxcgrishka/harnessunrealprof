"""Detect unchanged editor inspection loops without manufacturing native results."""
import copy

from ..unreal.contracts.action_contract import is_mutating, references
from ..unreal.contracts.identity import command_key
from ..security import signature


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
    # Conditional reads and result references belong to an execution document.
    # Their concrete input is not established by its unevaluated JSON arguments.
    if any(c.get('condition') or any(references(c.get('arguments', {}))) for c in commands):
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


def partition_read_commands(commands, history, *, phase='action'):
    """Keep novel reads while redirecting redundant observations to their evidence.

    Callers must pass the current freshness interval, excluding inherited history
    until targets have been observed again. Commands are never replaced with
    synthetic results. The returned feedback supplies the exact recorded bindings.
    Never suppress a live read. Independent editor-world queries can accompany
    stable reads, but Play probes, conditions, references and writes stay intact.
    """
    if phase != 'action' or not commands or any(
            not isinstance(c, dict) or c.get('action') not in STABLE_READS | {'gameplay.inspect_level', 'level.inspect'}
            or c.get('depends_on') or c.get('condition') or any(references(c.get('arguments', {}))) for c in commands):
        return commands, None
    novel, repeated, rows = [], [], {}
    confirmations = []
    for command in commands:
        evidence = repeated_read_evidence([command], history, phase=phase)
        if evidence is None:
            novel.append(command)
            continue
        repeated.append(command['id'])
        row = evidence['observations'][0]
        rows.setdefault(command_key(command), row)
        # Two independently obtained, identical snapshots establish a repeated
        # observation even when the planner shuffles or mixes read batches.
        earlier = repeated_read_evidence([command], history[:row['history_index']], phase=phase)
        confirmations.append(evidence['confirmed_repeat'] or bool(
            earlier and earlier['observations'][0]['evidence_signature'] == row['evidence_signature']))
    if not repeated:
        return commands, None
    return novel, {
        'reason': 'Editor reads already succeeded after the last mutation.',
        'confirmed_repeat': not novel and all(confirmations),
        'repeated_command_ids': repeated,
        'observations': list(rows.values()),
        'next': ('Use the referenced observations for repeated reads. Execute the retained novel commands '
                 'to obtain missing evidence. References describe previous results, never a new Unreal response.'),
    }
