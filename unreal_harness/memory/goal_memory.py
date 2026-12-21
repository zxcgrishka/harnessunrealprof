"""Bounded checkpoint memory. Observations retain their source and uncertainty."""
import copy
import json

from ..unreal.contracts.identity import command_key
from ..security import signature

LIMIT = 32


def _text(value, limit=400):
    return str(value or '')[:limit]


def _value(value):
    if len(json.dumps(value, ensure_ascii=False, default=str)) <= 800:
        return copy.deepcopy(value)
    return {'summary': _text(json.dumps(value, ensure_ascii=False, default=str), 800), 'truncated': True}


def _put(rows, row, key):
    existing = next((r for r in rows if r[key] == row[key]), None)
    if existing is not None:
        rows.remove(existing)
    rows.append(row)
    del rows[:-LIMIT]


def remember(plan, item, result):
    """Record one stage attempt without certifying requirements or changing policy.

    The checkpoint persists this dictionary with the plan. Result task IDs make
    replay idempotent. Repeat signatures exclude transient command and task IDs.
    A successful mutation records a change, never an outcome fact.
    """
    memory = plan.setdefault('working_memory', {'version': 1, 'attempts': [], 'facts': [],
                                               'problems': [], 'alternatives': [], 'progress': []})
    stage = item.get('stage_id') or item.get('task_id') or item.get('title', '')
    attempt = str(result.get('task_id') or signature(result))
    if attempt in memory['attempts']:
        return
    memory['attempts'] = (memory['attempts'] + [attempt])[-LIMIT:]
    source = {'stage_id': stage, 'task_id': result.get('task_id')}
    checks = result.get('latest_acceptance') or []
    if not checks and not result.get('acceptance_stale'):
        latest = next((h for h in reversed(result.get('history') or [])
                       if h.get('phase') == 'acceptance'), {})
        checks = latest.get('checks') or []
    passed = 0
    for check in checks:
        if not isinstance(check, dict):
            continue
        key = signature([stage, check.get('id')])
        row = dict(source, key=key, check_id=check.get('id'), description=_text(check.get('description')),
                   actual=_value(check.get('actual')), expected=_value(check.get('expected')),
                   verified=check.get('success') is True)
        _put(memory['facts'], row, 'key')
        passed += row['verified']
    for entry in result.get('history') or []:
        doc, response = entry.get('document') or {}, entry.get('result') or {}
        if doc.get('dry_run') or response.get('dry_run'):
            continue
        requested = {c.get('id'): c for c in doc.get('commands') or []}
        for reply in response.get('commands') or []:
            cmd = requested.get(reply.get('id'))
            if not cmd or reply.get('skipped'):
                continue
            key = command_key(cmd)
            old = next((p for p in memory['problems'] if p['key'] == key), {})
            if reply.get('success') is True:
                if old:
                    _put(memory['problems'], dict(old, status='operation_recovered', **source), 'key')
                continue
            if reply.get('success') is not False:
                continue
            _put(memory['problems'], dict(source, key=key, action=cmd['action'],
                 error=_text(reply.get('error')), code=reply.get('error_code'),
                 repetitions=old.get('repetitions', 0) + 1, status='unresolved'), 'key')
    if result.get('success') and passed and passed == len(checks):
        for problem in memory['problems']:
            if problem['stage_id'] == stage and problem.get('phase'):
                problem['status'] = 'stage_verified'
    if not result.get('success'):
        error = _text(result.get('error') or result.get('question'))
        key = signature([stage, result.get('phase'), error])
        old = next((p for p in memory['problems'] if p['key'] == key), {})
        _put(memory['problems'], dict(source, key=key, error=error, phase=result.get('phase'),
             repetitions=old.get('repetitions', 0) + 1, status='unresolved'), 'key')
    for review in item.get('reviews', {}).values():
        if review.get('decision') in {'alternative', 'revise'}:
            approach = _text(review['approach'])
            _put(memory['alternatives'], dict(source, key=signature([stage, approach]),
                 approach=approach, status='proposed'), 'key')
    for entry in result.get('history') or []:
        recovery = entry.get('recovery') or (entry.get('decision') if entry.get('phase') == 'recovery' else {}) or {}
        if isinstance(recovery, dict) and recovery.get('approach'):
            approach = _text(recovery['approach'])
            _put(memory['alternatives'], dict(source, key=signature([stage, approach]),
                 approach=approach, status='proposed'), 'key')
    _put(memory['progress'], dict(source, stage_id=stage, passed=passed, total=len(checks),
         status=item.get('status'), stage_success=result.get('success') is True,
         changes=[_text(p, 240) for p in result.get('changed_objects') or []][:8]), 'stage_id')


def projection(plan):
    """Return detached model context, never authorization or completion evidence."""
    memory = plan.get('working_memory') or {}
    return copy.deepcopy(dict(original_goal=_text(plan.get('task'), 1600),
         facts=memory.get('facts', [])[-12:],
         unresolved=[p for p in memory.get('problems', []) if p['status'] == 'unresolved'][-8:],
         alternatives=memory.get('alternatives', [])[-6:], progress=memory.get('progress', [])[-12:],
         guidance='Repeated failures need a different approach or independent work. '
                  'Facts are scoped observations. Changes and proposed alternatives do not verify outcomes.'))
