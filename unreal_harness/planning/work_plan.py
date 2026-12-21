"""Versioned, evidence-based milestones. Only the host can mark checks verified."""
import copy
from ..unreal.contracts.action_contract import is_mutating
from ..security import signature


PLAY = 'gameplay.verify_startup'


def implementation_targets(value):
    """Extract observed asset identities from a fixed contract, including Play steps."""
    targets = []
    if isinstance(value, dict):
        for nested in value.values():
            targets.extend(implementation_targets(nested))
    elif isinstance(value, list):
        for nested in value:
            targets.extend(implementation_targets(nested))
    elif isinstance(value, str) and value.startswith('/Game/'):
        # Generated class identities still refer to the same Blueprint asset.
        targets.append(value.rsplit('.', 1)[0] if '.' in value else value)
    return list(dict.fromkeys(targets))


def progress_summary(plan):
    """Report verification coverage without inferring gameplay from technical checks."""
    items = plan.get('items', [])
    behavior = [i for i in items if 'behavior' in i.get('verification_kinds', [])]
    technical = [i for i in items if 'technical' in i.get('verification_kinds', [])]
    return dict(technical_verified=sum(i['status'] == 'verified' for i in technical),
                technical_total=len(technical),
                behavior_verified=sum(i['status'] == 'verified' for i in behavior),
                behavior_total=len(behavior))


def automatic_items(criteria, actions):
    """Keep probes for the same object together and run behavioral checks last."""
    groups = {}
    for criterion in criteria:
        command = criterion['command']
        args = command.get('arguments', {})
        target = next((args[k] for k in ('blueprint', 'asset', 'object', 'material', 'path', 'world')
                       if isinstance(args.get(k), str)), None)
        if target and target.startswith('/Game/') and target.endswith('.' + target.split('/')[-1].split('.')[0]):
            target = target.rsplit('.', 1)[0]
        play = command['action'] == PLAY
        key = (play, criterion['id'] if play else target or command['action'])
        title = criterion.get('description') or command['action']
        if target and not play:
            title = target
        item = groups.setdefault(key, dict(title=title[:200], checks=[], writes=sorted(actions)))
        item['checks'].append(criterion['id'])
    items = [groups[key] for key in sorted(groups, key=lambda key: key[0])]
    if len(items) > 20:
        rest = [cid for item in items[19:] for cid in item['checks']]
        items = items[:19] + [dict(title='Оставшиеся проверки', checks=rest, writes=sorted(actions))]
    return items


def play_segments(steps):
    """Indices only. A capture/input and its assertion share one scenario and world."""
    segments = []
    start = 0
    for index, step in enumerate(steps):
        kind = step['kind']
        if not (kind.startswith('assert_') or kind in {'wait_state', 'invoke_event'}):
            continue
        label = step.get('event') or step.get('widget_name') or step.get('property') or kind
        if kind == 'invoke_event':
            label = str(label) + ' ' + str(index + 1)
        segments.append(dict(start=start, end=index, title=label, status='pending'))
        start = index + 1
    if start < len(steps):
        segments.append(dict(start=start, end=len(steps) - 1, title=steps[-1]['kind'], status='pending'))
    return segments


def record_play(plan, probes, responses, seq):
    """Record only a contiguous, matching trace. Never turn partial Play into acceptance."""
    confirmed = []
    for criterion, result in zip(probes, responses):
        segments = plan.get('play_segments', {}).get(criterion['id'])
        if not segments:
            continue
        cmd = criterion['command']
        reply = next((c for c in result.get('commands', []) if c.get('id') == cmd['id']
                      and c.get('action') == PLAY and not c.get('skipped')), {})
        data = reply.get('data')
        actual = (data.get('steps') or []) if isinstance(data, dict) else []
        passed = 0
        for index, (expected, observed) in enumerate(zip(cmd['arguments']['steps'], actual)):
            if (not isinstance(observed, dict) or observed.get('index') != index
                    or observed.get('kind') != expected['kind'] or observed.get('passed') is not True):
                break
            passed += 1
        for part in segments:
            part.update(status='passed' if part['end'] < passed else 'pending', evidence_seq=seq)
            if part['status'] == 'passed':
                confirmed.append((criterion['id'], part['end']))
    return confirmed


def objective(plan, criteria, matches, ready=()):
    """Choose one implementation target. Fresh readbacks guide routing only."""
    if not plan.get('automatic'):
        return None
    remaining = set(matches)
    order = {cid: i for i, cid in enumerate(ready)}
    for index, item in sorted(enumerate(plan['items']), key=lambda pair: min(
            (order.get(cid, len(order)) for cid in pair[1]['checks'] if cid not in remaining), default=len(order))):
        pending = [cid for cid in item['checks'] if cid not in remaining]
        pending.sort(key=lambda cid: order.get(cid, len(order)))
        if not pending:
            continue
        target = dict(number=index + 1, total=len(plan['items']), title=item['title'], checks=pending)
        probes = [c for c in criteria if c['id'] in pending]
        behavioral = any(c['command']['action'] == PLAY for c in probes)
        target.update(intent='implement_behavior' if behavioral else 'prepare_asset',
                      verification='full_play' if behavioral else 'readback',
                      implementation_targets=implementation_targets([c['command'].get('arguments', {}) for c in probes]),
                      behavior_verified=False)
        parts = plan.get('play_segments', {}).get(pending[0], [])
        part = next((p for p in parts if p['status'] != 'passed'), None)
        if part:
            criterion = next(c for c in criteria if c['id'] == pending[0])
            steps = criterion['command']['arguments']['steps']
            target.update(first_step=part['start'] + 1, last_step=part['end'] + 1,
                          scenario_size=len(steps), steps=steps[part['start']:part['end'] + 1])
        return target
    return dict(number=len(plan['items']), total=len(plan['items']), checks=[], title='Итоговая проверка',
                intent='verify_outcome', verification='final', implementation_targets=[])


def publish(criteria, actions, previous=None, *, reason, milestones=None):
    ids = [c['id'] for c in criteria]
    automatic = milestones is None
    if automatic:
        milestones = automatic_items(criteria, actions)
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
        if automatic:
            items[-1]['verification_kinds'] = sorted({
                'behavior' if c['command']['action'] == PLAY else 'technical'
                for c in criteria if c['id'] in checks})
    if seen != set(ids):
        raise ValueError('Milestones must cover all fixed criteria exactly once')
    plan = {'revision': (previous or {}).get('revision', 0) + 1, 'reason': reason,
            'criteria_hash': signature(criteria), 'items': items, 'automatic': automatic}
    if automatic:
        plan['play_segments'] = {c['id']: play_segments(c['command']['arguments']['steps']) for c in criteria
                                 if c['command']['action'] == PLAY and c['command'].get('arguments', {}).get('steps')}
    return plan


def refresh_default(plan, actions):
    """Only host-generated, unconstrained milestones follow live tool changes."""
    items = plan.get('items', [])
    if not items:
        return False
    if plan.get('automatic'):
        return ('play_segments' not in plan or any('verification_kinds' not in item for item in items)
                or any(set(item['writes']) != set(actions) for item in items))
    if len(items) != 1:
        return False
    automatic = plan.get('automatic')
    if automatic is None:
        automatic = (plan.get('reason') in {'Fixed acceptance criteria', 'User clarification'}
                     and items[0].get('title') == 'Verify requested outcome')
    return automatic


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
