"""Project recorded execution into bounded, attributable evidence for dialogue."""
import copy
import json


def _bounded(value, limit=1200):
    text = str(value)
    return text if len(text) <= limit else text[:limit] + '…'


def _ref(state, index):
    return dict(task_id=state.get('task_id'), event_index=index)


def task_evidence(state):
    """Keep outcomes separate from intentions and retain the latest actual Play result.

    Input is a loaded checkpoint. Parent traversal belongs to the caller. A resumed
    checkpoint may contain inherited events, whose origin is marked explicitly.
    """
    events = state.get('events') or []
    start = max((i for i, event in enumerate(events) if event.get('kind') == 'host_build'), default=0)
    report = state.get('report') or {}
    changes, errors, checks = [], [], []
    last_play = last_failed_play = None
    requests = {}
    for index, event in enumerate(events):
        kind = event.get('kind')
        if kind == 'unreal_request':
            document = event.get('document') or {}
            requests[document.get('run_id')] = document
        elif kind == 'unreal_response':
            result = event.get('result') or {}
            document = requests.pop(event.get('request_id'), {})
            if document.get('dry_run') or result.get('dry_run'):
                continue
            requested = {c.get('id'): c for c in document.get('commands', [])}
            for command in result.get('commands', []):
                if command.get('skipped'):
                    continue
                action = command.get('action')
                if action == 'gameplay.verify_startup':
                    if requested.get(command.get('id'), {}).get('action') != action:
                        continue
                    data = command.get('data') or {}
                    steps = data.get('steps') or []
                    failure = next((step for step in steps if step.get('passed') is False), None)
                    arguments = requested.get(command.get('id'), {}).get('arguments') or {}
                    last_play = dict(success=command.get('success') is True,
                                     inherited=index < start, phase=event.get('phase'),
                                     error=_bounded(command.get('error', '')),
                                     error_code=command.get('error_code'),
                                     passed_steps=sum(s.get('passed') is True for s in steps),
                                     observed_steps=len(steps),
                                     scenario_size=len(arguments.get('steps') or []),
                                     failed_step=copy.deepcopy(failure),
                                     reference=_ref(state, index))
                    if failure and isinstance(failure.get('index'), int):
                        step_index = failure['index']
                        scenario = arguments.get('steps') or []
                        if 0 <= step_index < len(scenario):
                            last_play['requested_step'] = copy.deepcopy(scenario[step_index])
                    if not last_play['success']:
                        last_failed_play = last_play
                if index < start:
                    continue
                changed = command.get('changed_objects') or []
                if changed:
                    changes.append(dict(action=action, success=command.get('success') is True,
                                        objects=list(changed)[:32], reference=_ref(state, index)))
                if command.get('success') is False:
                    errors.append(dict(action=action, error=_bounded(command.get('error', '')),
                                       error_code=command.get('error_code'), reference=_ref(state, index)))
        elif kind == 'verification' and index >= start:
            checks = [dict(id=c.get('id'), description=_bounded(c.get('description', ''), 240),
                           success=c.get('success') is True,
                           actual=copy.deepcopy(c.get('actual')), expected=copy.deepcopy(c.get('expected')),
                           reference=_ref(state, index)) for c in event.get('checks', [])]
    return dict(version=1, task_id=state.get('task_id'), task=state.get('task', ''),
                parent_task_id=state.get('parent_task_id'), status=state.get('status'),
                attempt_start=start, stop=dict(phase=report.get('phase'),
                                              error=_bounded(report.get('error') or report.get('question') or ''),
                                              success=report.get('success') is True),
                changes=changes[-32:], inspection_errors=errors[-12:], checks=checks,
                last_play=last_play, last_failed_play=last_failed_play,
                verification_scope='Recorded observations. Historical Play and current task status are independent.')


def format_evidence(state):
    """Render exact observations without asking an editing agent to interpret an archive."""
    evidence = task_evidence(state)
    stop = evidence['stop']
    lines = [f"Задача {evidence['task_id']} · {evidence['status']} · {stop['phase']}"]
    if stop['error']:
        lines.append(stop['error'])
    changed = sorted({path for item in evidence['changes'] for path in item['objects']})
    if changed:
        lines.append('Зафиксированы изменения ' + ', '.join(changed))
    play = evidence['last_play']
    if play:
        origin = 'в предыдущей попытке' if play['inherited'] else 'в этой попытке'
        outcome = 'успешен' if play['success'] else 'не прошёл'
        lines.append(f"Последний Play {origin} {outcome}. Пройдено {play['passed_steps']} шагов из {play['scenario_size']}.")
        if play['phase'] == 'incremental_verification':
            lines.append('Это промежуточный фрагмент сценария. Полная приёмка требует отдельного результата.')
        if play['failed_step']:
            lines.append('Наблюдение при сбое ' + _bounded(json.dumps(play['failed_step'], ensure_ascii=False)))
            if play.get('requested_step'):
                lines.append('Условие сценария ' + _bounded(json.dumps(play['requested_step'], ensure_ascii=False)))
        elif play['error']:
            lines.append(play['error'])
        lines.append(f"Источник — событие {play['reference']['event_index']} журнала {evidence['task_id']}.")
    else:
        lines.append('Результатов Play в этом журнале нет.')
    failures = [item for item in evidence['inspection_errors'] if item['action'] != 'gameplay.verify_startup']
    if failures:
        lines.append('Последняя ошибка команды ' + str(failures[-1]['action']) + ' — ' + failures[-1]['error'])
    return '\n'.join(lines)
