"""Reconcile a planner's proposed stop with current, query-bound observations."""
from .acceptance import evaluate_criteria
from .action_contract import is_mutating
from .control import command_key
from .verification import equivalent


def _current_reads(history):
    """Keep the last result per query. Never cross an attempted write or reuse a failed read."""
    reads = {}
    for entry in history:
        if entry.get('phase') == 'acceptance':
            batches = [([probe], result) for probe, result in zip(entry.get('probes', []), entry.get('results', []))]
        else:
            doc = entry.get('document', {})
            if doc.get('dry_run') or 'preflight' in entry.get('phase', ''):
                continue
            batches = [(doc.get('commands', []), entry.get('result', {}))]
        for commands, result in batches:
            if not commands:
                continue
            if any(is_mutating(cmd) for cmd in commands):
                reads.clear()
                continue
            if not isinstance(result, dict):
                result = {}
            returned = {item.get('id'): item for item in result.get('commands', [])}
            for command in commands:
                key = command_key(command)
                item = returned.get(command.get('id'), {})
                reads.pop(key, None)
                if (result.get('success') and not result.get('dry_run') and item.get('success')
                        and not item.get('skipped') and isinstance(item.get('data'), dict)):
                    reads[key] = item
    return reads


def _endpoints(graph, expected):
    """Report observed pins separately from missing nodes. Similar titles need distinct GUIDs."""
    matches = {}
    for side, direction in [('from', 'output'), ('to', 'input')]:
        target = expected.get(side)
        if not isinstance(target, dict):
            continue
        selector = {k: v for k, v in target.items() if k in ('title', 'function_name', 'class', 'guid', 'owner_class')}
        if not selector:
            continue
        candidates = []
        for node in graph.get('nodes', []):
            if not isinstance(node, dict) or not equivalent(node, selector) or not node.get('guid'):
                continue
            pins = [pin['name'] for pin in graph.get('pins', [])
                    if isinstance(pin, dict) and pin.get('node_guid') == node['guid'] and pin.get('direction') == direction
                    and pin.get('name') and ('pin' not in target or pin['name'] == target['pin'])]
            candidates.append({'guid': node['guid'], 'pins': pins[:12]})
        matches[side] = {'selector': selector, 'matches': candidates[:4], 'count': len(candidates)}
    return matches


def review_evidence(criteria, history, catalog):
    """Diagnostic only. Host verification still reruns the original probes."""
    reads = _current_reads(history)
    findings = []
    for criterion in criteria:
        command = criterion['command']
        if criterion.get('compare_to') or is_mutating(command):
            continue
        item = reads.get(command_key(command))
        if not item:
            continue
        reply = {'success': True, 'commands': [dict(item, id=command['id'])]}
        if evaluate_criteria([criterion], [reply])[0]['success']:
            continue
        action = command['action']
        finding = {'criterion': criterion['id'], 'observed_by': action, 'path': criterion['path']}
        if (action == 'blueprint.graph.inspect' and criterion['path'] == 'connections'
                and isinstance(criterion.get('value'), dict)):
            finding['endpoints'] = _endpoints(item['data'], criterion['value'])
        findings.append(finding)
    if not findings:
        return None
    probes = {f['observed_by'] for f in findings}
    tools = [m['name'] for m in catalog if m.get('mutates') and probes.intersection(m.get('verification_actions') or [])]
    return {'unmet_in_observations': findings[:8], 'related_actions': tools[:12]}
