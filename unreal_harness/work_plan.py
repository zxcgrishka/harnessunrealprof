"""Versioned, evidence-based milestones. Only the host can mark checks verified."""
import copy
from .action_contract import is_mutating
from .control import signature


def publish(criteria, actions, previous=None, *, reason, milestones=None):
    ids = [c['id'] for c in criteria]
    automatic = milestones is None
    if automatic:
        milestones = [{'title': 'Verify requested outcome', 'checks': ids, 'writes': sorted(actions)}]
    if not isinstance(milestones, list) or not 1 <= len(milestones) <= 20:
        raise ValueError('Plan requires 1–20 milestones')
    seen, items = set(), []
    for item in milestones:
        checks, writes = item['checks'], item['writes']
        if not item['title'].strip() or not checks or seen.intersection(checks) or len(set(checks)) != len(checks):
            raise ValueError('Each milestone needs a title and unique acceptance checks')
        if not set(writes).issubset(actions):
            raise ValueError('Plan uses unavailable writes')
        seen.update(checks)
        items.append({'title': item['title'], 'checks': list(checks), 'writes': list(writes),
                      'status': 'planned' if items else 'active', 'evidence': []})
    if seen != set(ids):
        raise ValueError('Milestones must cover all fixed criteria exactly once')
    return {'revision': (previous or {}).get('revision', 0) + 1, 'reason': reason,
            'criteria_hash': signature(criteria), 'items': items, 'automatic': automatic}


def refresh_default(plan, actions):
    """Only host-generated, unconstrained milestones follow live tool changes."""
    items = plan.get('items', [])
    if len(items) != 1:
        return False
    automatic = plan.get('automatic')
    if automatic is None:
        automatic = (plan.get('reason') in {'Fixed acceptance criteria', 'User clarification'}
                     and items[0].get('title') == 'Verify requested outcome')
    return automatic and set(items[0]['writes']) != set(actions)


def allow_batch(plan, commands):
    mutations = {c['action'] for c in commands if is_mutating(c)}
    if not mutations:
        return
    item = next((i for i in plan['items'] if i['status'] != 'verified'), None)
    if not item or not mutations.issubset(item['writes']):
        raise ValueError('Write outside the active milestone; review evidence and revise the plan')


def record_checks(plan, checks, evidence_seq):
    passed = {c['id'] for c in checks if c.get('success')}
    active = True
    result = copy.deepcopy(plan)
    for item in result['items']:
        item['evidence'] = [evidence_seq] if active else []
        if active and set(item['checks']).issubset(passed):
            item['status'] = 'verified'
        else:
            item['status'] = 'active' if active else 'planned'
            active = False
    return result
