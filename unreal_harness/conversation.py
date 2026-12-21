"""Resolve session turns without invoking the planner or acquiring an editor."""
import re
from dataclasses import dataclass

from .action_contract import is_mutating
from .task_evidence import format_evidence
from .task_store import load_task


@dataclass(frozen=True)
class Turn:
    intent: str
    task_id: str = ''
    message: str = ''
    blocked: bool = False


def intent(text):
    value = ' '.join(text.casefold().split()).rstrip('.!…')
    if value in {'дальше', 'продолжи', 'продолжай', 'продолжи работу', 'продолжай работу',
                 'continue', 'resume', 'keep going'}:
        return 'continue'
    if value == '/next':
        return 'advance'
    if re.fullmatch(
            r'(?:я |мы )?(?:проверил[аи]?|проверено|подтверждаю|i (?:checked|verified))'
            r'[, .!—-]+(?:(?:(?:что )?(?!(?:\w+ )*(?:не|нет|нельзя|но|если|без)\b)'
            r'(?:[\w-]+ ){1,6}(?:нормально|работает|хорошо|ок|в порядке|исправно)|it works)[, .!—-]+)?'
            r'(?:(?:можешь |можно )?(?:приступай|приступать|переходи|перейди|перейти) к следующ(?:ей задаче|ему этапу|ему шагу)'
            r'|(?:продолжай|дальше)|(?:go to |proceed to )?(?:the )?next (?:task|stage|step))', value):
        return 'advance'
    if re.search(r'(?:приступай|переходи|перейди) к следующ(?:ей задаче|ему этапу|ему шагу)$', value):
        return 'confirm_transition'
    if (re.search(r'\b(?:почему|что (?:именно |пошло |случилось|не |удалось|было)|какая|какие|в ч[её]м|где|есть ли|why|what|which)\b', value)
            and re.search(r'задач|упал|проверк|подтверд|ошиб|прошл|сбой|случилось|не так|прогресс|останов|не получ|failed|failure|last task|went wrong', value)
            and not re.search(r'\b(?:исправ\w*|сдела\w*|созда\w*|проверь|запусти|измени|продолж\w*|удали|fix|create|run|change)\b', value)):
        return 'explain'
    return 'task'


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
        from .prompt_plan import advance_plan
        advance_plan(state, text)  # Validate before editor startup.
    return Turn('advance' if kind == 'advance' else 'resume', ident)
