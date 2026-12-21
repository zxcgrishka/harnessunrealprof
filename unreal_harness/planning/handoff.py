"""Validate explicit handoff without invoking a planner or editor."""
import copy
from . import goal_graph


def current_item(plan):
    if not plan.get('graph_version'):
        return next(i for i in plan['items'] if i['status'] in {'planned', 'active'})
    item = goal_graph.select(plan)
    if not item:
        raise ValueError('Нет доступных этапов. Проверьте незавершённые зависимости.')
    return item


def advance_plan(state, text):
    """A manual handoff changes scheduling, never the truth of a check."""
    from ..session.intent import intent
    from ..recovery.strategies import effective_criteria
    from ..verification.acceptance import validate_criteria
    plan = copy.deepcopy(state.get('prompt_plan') or {})
    items = plan.get('items', [])
    active = [i for i in items if i['status'] == 'active']
    if (intent(text) != 'advance' or state.get('status') != 'stopped' or len(active) != 1
            or active[0].get('task_id') != state['task_id'] or current_item(plan) is not active[0]
            or not any(i['status'] == 'planned' for i in items)):
        raise ValueError('Нет следующего этапа в сохранённом плане. Укажите новую задачу.')
    report = state['report']
    if (report.get('phase') not in {'verify', 'verification', 'agent', 'unsupported', 'budget', 'recovery', 'stagnation'}
            or report.get('error_category') == 'permissions' or report.get('outcome') == 'declined'
            or state.get('verify') or state.get('scene_program') or not state.get('criteria')
            or state.get('permissions') in {'read-only', 'plan'} or plan.get('read_only')
            or not plan.get('requirements')):
        raise ValueError('Этот этап требует отдельного решения. Используйте /show ' + state['task_id'])
    probes = effective_criteria(state['criteria'], state.get('probe_overrides', {}))
    validate_criteria(probes, {c['command']['action'] for c in probes})
    active[0].update(status='accepted_by_user', deferred_checks=probes, acknowledgement={
        'text': text, 'task_id': state['task_id'], 'phase': report.get('phase'),
        'unconfirmed': [c['id'] for c in probes], 'automated_verification': False})
    return plan
