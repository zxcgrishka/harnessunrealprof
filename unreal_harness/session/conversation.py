"""Resolve session turns without invoking the planner or acquiring an editor."""
import re
from .intent import intent
from dataclasses import dataclass

from ..unreal.contracts.action_contract import is_mutating
from ..diagnostics.evidence import format_evidence
from .store import load_task


@dataclass(frozen=True)
class Turn:
    intent: str
    task_id: str = ''
    message: str = ''
    blocked: bool = False


def subject(project, session):
    """Follow only passive conversational wrappers within this project."""
    seen = set()
    while session and session not in seen:
        seen.add(session)
        state = load_task(project, session)
        report = state['report']
        if (intent(state['task']) == 'task' or state['status'] != 'stopped'
                or report.get('phase') not in {'unsupported', 'agent'}
                or not state.get('parent_task_id') or state.get('criteria')
                or report.get('changed_objects') or report.get('partial_changes')
                or report.get('outcome') == 'declined'
                or any(is_mutating(c) for e in state['events'] if e.get('kind') == 'unreal_request'
                       for c in e['document']['commands'])):
            return state
        session = state['parent_task_id']
    raise ValueError('Не удалось однозначно определить исходную задачу.')


def route(project, session, text, mode):
    kind = intent(text)
    if kind in {'advance', 'confirm_transition'} and (not session or mode not in {'review', 'auto'}):
        return Turn('answer', session or '', 'Для перехода выберите /continue ID и режим review или auto.', blocked=True)
    if kind == 'task' or not session or mode == 'plan':
        return Turn('task')
    if kind == 'explain':
        state = subject(project, session)
        return Turn('answer', state['task_id'], format_evidence(state))
    if mode not in {'auto', 'review'}:
        return Turn('answer', session, 'Продолжение с изменениями недоступно в режиме чтения.')
    state = subject(project, session)
    ident = state['task_id']
    report = state['report']
    if report.get('phase') == 'clarification':
        return Turn('answer', ident, f"Нужен ответ на уточнение. /answer {ident} {report.get('question', '')}", blocked=True)
    if report.get('outcome') == 'declined':
        return Turn('answer', ident, f'Предложение отклонено. Для пересмотра введите /resume {ident}', blocked=True)
    if state['status'] != 'stopped' or report.get('success'):
        return Turn('answer', ident, 'Нет остановленного этапа. Укажите следующую задачу.')
    if kind == 'confirm_transition':
        return Turn('answer', ident, f'Чтобы отложить проверки и перейти к следующему этапу, введите /next {ident}', blocked=True)
    if kind == 'advance':
        from ..planning.handoff import advance_plan
        advance_plan(state, text)  # Validate before editor startup.
    return Turn('advance' if kind == 'advance' else 'resume', ident)
