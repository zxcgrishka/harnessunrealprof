"""Reconcile a planner's proposed stop with current, query-bound observations."""
import re
from ..verification.acceptance import evaluate_criteria
from ..unreal.contracts.action_contract import is_mutating
from ..unreal.contracts.catalog import authoring_contracts
from ..unreal.contracts.identity import command_key
from ..verification.checks import equivalent
from ..recovery.read_progress import STABLE_READS


def continuation_summary(history, criteria):
    """Historical leads for reconciliation. Never certify a check from a checkpoint."""
    reads = _current_reads(history)
    edits, inspected, refresh = [], set(), []
    for entry in reversed(history):
        document, result = entry.get('document', {}), entry.get('result', {})
        if not isinstance(result, dict) or document.get('dry_run') or result.get('dry_run') or 'preflight' in entry.get('phase', ''):
            continue
        answers = {c.get('id'): c for c in result.get('commands', [])}
        for cmd in reversed(document.get('commands', [])):
            reply = answers.get(cmd.get('id'), {})
            if not reply.get('success') or reply.get('skipped'):
                continue
            if is_mutating(cmd):
                if len(edits) < 8:
                    edits.append({'action': cmd['action'], 'id': cmd['id'],
                                  'changed_objects': (reply.get('changed_objects') or result.get('changed_objects') or [])[:4]})
            elif not edits:
                inspected.add(command_key(cmd))
    seen = set()
    for criterion in criteria:
        cmd = criterion['command']
        key = command_key(cmd)
        if (key in reads and key not in seen and cmd['action'] in STABLE_READS | {'gameplay.inspect_level'}
                and not cmd.get('condition')):
            refresh.append(criterion['id'])
            seen.add(key)
    return {'historical_edits': edits[::-1], 'distinct_reads_since_edit': len(inspected),
            'refresh_criteria': refresh,
            'next': 'Historical only. Reconcile exact targets once. Use current observations to address the next '
                    'unmet criterion. Preserve successful edits and avoid restarting general discovery.'}


def observed_matches(criteria, history, *, working_matches=None):
    """Provisional routing hints only. Real acceptance still runs every probe."""
    reads = _current_reads(history)
    matches = []
    for criterion in criteria:
        command = criterion['command']
        if criterion.get('compare_to') or command['action'] not in STABLE_READS | {'gameplay.inspect_level'}:
            continue
        item = reads.get(command_key(command))
        if item:
            if working_matches is not None:
                working_matches.discard(criterion['id'])
            reply = {'success': True, 'commands': [dict(item, id=command['id'])]}
            if evaluate_criteria([criterion], [reply])[0]['success']:
                matches.append(criterion['id'])
                if working_matches is not None:
                    working_matches.add(criterion['id'])
    return matches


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


def missing_authoring_contracts(history, catalog, plan, visible):
    """A missing operation in a bounded window is not a missing capability."""
    if not visible:
        return []
    current = _current_reads(history)
    reads = []
    for row in reversed(history):
        if row.get('phase') not in {'action', 'recovery_inspect'}:
            continue
        for cmd in row.get('document', {}).get('commands', []):
            if command_key(cmd) in current:
                reads.append(cmd['action'])
    for read in dict.fromkeys(reads):
        group = authoring_contracts(catalog, [read], plan)
        missing = [name for name in group if name not in visible]
        if missing:
            return missing + [name for name in group if name in visible]
    return []


def allowed_catalog(catalog, plan):
    """Reapply milestone permissions before suggesting any runtime schema."""
    if not plan:
        return catalog
    active = next((item for item in plan['items'] if item['status'] != 'verified'), None)
    writes = set(active['writes']) if active else set()
    return [m for m in catalog if not m['mutates'] or m['name'] in writes]


def review_stop(reason, criteria, history, catalog, plan, visible, required=()):
    """Compare this decision's actual window with the authorized runtime, not earlier windows."""
    permitted = allowed_catalog(catalog, plan)
    facts = review_evidence(criteria, history, permitted) or {}
    if visible is None:
        return facts
    by_name = {m['name']: m for m in permitted}
    mentioned = re.findall(r'\b[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+\b', reason.casefold())
    candidates = [*mentioned, *required, *facts.get('related_actions', []),
                  *missing_authoring_contracts(history, permitted, plan, visible)]
    missing = [n for n in dict.fromkeys(candidates) if n in by_name and n not in visible
               and n != 'gameplay.verify_startup' and (by_name[n]['mutates'] or n in mentioned)]
    if missing:
        facts.update(missing_contracts=missing, review='Available in the live catalog but absent from the last step. '
                     'Use the supplied contracts or explain which operation or argument is still missing.')
    return facts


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
