"""Human-readable views over saved tasks; viewing never resumes execution."""
import json
import re

from .task_store import list_tasks, load_task


def continuation_target(project, session, text):
    """Resolve a standalone continuation only within the selected session."""
    def is_continuation(value):
        return ' '.join(value.casefold().split()).rstrip('.!…') in {
            'дальше', 'продолжи', 'продолжай', 'продолжи работу', 'продолжай работу',
            'continue', 'resume', 'keep going'}

    if not session or not is_continuation(text):
        return None
    seen = set()
    while session and session not in seen:
        seen.add(session)
        state = load_task(project, session)
        report = state['report']
        if state['status'] != 'stopped' or report.get('success'):
            return None
        if report.get('phase') == 'clarification':
            raise ValueError(f"Нужен ответ на уточнение. /answer {session} {report.get('question', '')}")
        if report.get('outcome') == 'declined':
            raise ValueError(f"Предложение отклонено. Для повторного рассмотрения введите /resume {session}")
        if not is_continuation(state['task']):
            return session
        # Legacy clients planned the continuation itself as a new task. Only
        # bypass a failed, inspection-only wrapper with a known parent.
        from .action_contract import is_mutating
        if (report.get('phase') != 'unsupported' or state.get('criteria')
                or report.get('changed_objects') or report.get('partial_changes')
                or any(is_mutating(c) for e in state['events'] if e.get('kind') == 'unreal_request'
                       for c in e['document']['commands'])):
            return session
        session = state.get('parent_task_id')
    return None


def _text(value, limit=240):
    value = re.sub(r"[\x00-\x1f\x7f]", " ", str(value))
    value = " ".join(value.split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def resolve_task_id(project, selector=None, *, tasks=None):
    """Resolve an exact ID or unique hexadecimal prefix in this project."""
    rows = list_tasks(project) if tasks is None else tasks
    if not selector:
        if not rows:
            raise ValueError("Сохранённых задач пока нет.")
        return rows[0]["task_id"]
    if not re.fullmatch(r"[0-9a-f]{1,32}", selector):
        raise ValueError("Укажите ID задачи или его однозначный префикс из /tasks.")
    matches = [row["task_id"] for row in rows if row["task_id"].startswith(selector)]
    if len(matches) > 1:
        raise ValueError("Неоднозначный ID: укажите больше символов из /tasks.")
    if not matches:
        raise ValueError("Задача не найдена в этом проекте: " + selector)
    return matches[0]


def context_report(project, selector=None):
    """Show request provenance without printing prompts, responses or hook payloads."""
    state = load_task(project, resolve_task_id(project, selector))
    events = state.get('events', [])
    start = max((i for i, e in enumerate(events) if e.get('kind') == 'host_build'), default=0)
    events = events[start:]
    snapshots = [e for e in events if e.get('kind') == 'context_snapshot']
    requests = [e for e in events if e.get('kind') == 'model_request']
    lines = [f"Задача {state['task_id']} · запросов {len(requests)} · снимков {len(snapshots)}"]
    if not snapshots:
        if requests:
            lines.append(f"Последний запрос ≈ {requests[-1].get('estimated_input_tokens', '?')} токенов")
        lines.append('Детальный снимок отсутствует.')
    else:
        last = snapshots[-1]
        lines.append(f"Окно {last['window']} · резерв {last['reserve']} · ввод ≈ {last['before_estimated_tokens']} → {last['estimated_input_tokens']}")
        for part in sorted(last['sections'], key=lambda p: -p['estimated_tokens']):
            suffix = ' · закреплено' if part['pinned'] else ''
            if part.get('stale_records'):
                suffix += f" · устарело {part['stale_records']}"
            lines.append(f"{_text(part['id'], 60)} · {_text(part['source'], 60)} · приоритет {part['priority']} · ≈ {part['estimated_tokens']}{suffix}")
        if last.get('omitted_sections'):
            lines.append('Исключено · ' + ', '.join(_text(k, 60) for k in last['omitted_sections']))
    for event in events:
        if event.get('kind') == 'skill_selection':
            lines.append('Скиллы · ' + (', '.join(_text(s['name']) for s in event['active']) or 'нет'))
            for name, reason in event.get('skipped', {}).items():
                lines.append(f"Пропущен {_text(name, 64)} · {_text(reason)}")
    runs = [e for e in events if e.get('kind') == 'hook_result']
    for run in runs:
        if not run.get('success'):
            lines.append(f"Ошибка хука · {_text(run.get('event'))} · {_text(run.get('name'))}")
    lines.append(f"Вызовов хуков {len(runs)} · ошибок {sum(not e.get('success') for e in runs)}")
    return '\n'.join(lines)


def format_tasks(tasks, *, active=None):
    if not tasks:
        return "Сохранённых задач пока нет."
    lines = ["Задачи (сначала последние; * — текущий контекст):"]
    for row in tasks:
        lines.append("{} {}  {} / {}  {}".format(
            "*" if row["task_id"] == active else " ", row["task_id"],
            _text(row.get("status", "unfinished"), 32), _text(row.get("phase") or "—", 32),
            _text(row.get("task") or row.get("error") or "—", 100)))
    lines.append("/show ID — подробности; /continue ID — выбрать контекст следующего запроса.")
    return "\n".join(lines)


def format_prompt_plan(plan):
    labels = {"active": "в работе", "planned": "ожидает", "verified": "проверено"}
    lines = ["План задач"]
    for index, item in enumerate(plan["items"], 1):
        lines.append(f"{index}. {_text(item['title'], 1200)} · {labels[item['status']]}")
    return "\n".join(lines)


def format_task(state):
    report = state["report"]
    status = state.get("status", "unfinished")
    if status == "running":
        status = "unfinished (исполнение не подтверждено)"
    lines = ["Задача " + state["task_id"], _text(state["task"], 1200),
             "Статус: {} | этап: {} | результат: {}".format(
                 status, _text(report.get("phase") or "—"), _text(report.get("outcome") or "—"))]
    if state.get("prompt_plan"):
        lines.append(format_prompt_plan(state["prompt_plan"]))
    plan = state.get("active_plan")
    if plan:
        lines.append(f"План · версия {plan['revision']} · {_text(plan['reason'])}")
        for index, item in enumerate(plan["items"], 1):
            lines.append(f"{index}. {_text(item['status'])} · {_text(item['title'])} · {', '.join(item['checks'])}")
            if item.get('evidence'):
                lines.append("   События проверки · " + ", ".join(map(str, item['evidence'])))
    if state.get("parent_task_id"):
        lines.append("Предыдущая задача: " + _text(state["parent_task_id"]))
    if report.get("proposal"):
        lines.append("Невыполненный пакет:")
        lines.extend("  " + json.dumps(command, ensure_ascii=False) for command in report["proposal"]["commands"])
    if report.get("question"):
        lines.append(_text(report["question"], 500))
        lines.append("/answer " + state["task_id"] + " ВАШ ОТВЕТ")
    lines.append("Ход задачи:")
    progress = []
    for event in state.get("events", []):
        kind = event.get("kind")
        if kind == "agent_step":
            step = event.get("step") or {}
            message = step.get("reason") or step.get("status")
        elif kind == "unreal_request":
            actions = [str(c.get("action", "?")) for c in (event.get("document") or {}).get("commands", [])]
            message = ("Dry-run: " if event["document"].get("dry_run") else "Unreal: ") + ", ".join(actions)
        elif kind == "recovery_started":
            message = "Восстановление: " + str((event.get("failure") or {}).get("category", "—"))
        elif kind in {"model_error", "model_validation_error", "policy_rejected"}:
            message = str(kind) + ": " + str(event.get("error") or "ошибка")
        else:
            continue
        if message:
            progress.append("  " + _text(message))
    lines.extend(progress[-20:] or ["  Шаги ещё не записаны."])
    if len(progress) > 20:
        lines.append("  Показаны последние 20 из {} шагов.".format(len(progress)))
    checks = report.get("latest_acceptance")
    stale = report.get("acceptance_stale")
    if stale is None:
        from .requirements import acceptance_snapshot
        _, stale = acceptance_snapshot(state.get("history", []))
    if stale:
        lines.append("Предыдущие проверки устарели после изменений. Нужна повторная проверка.")
        checks = []
    if checks is None:
        checks = next((h.get("checks", []) for h in reversed(state.get("history", []))
                       if h.get("phase") == "acceptance"), [])
    lines.append("Проверки (последние записанные результаты):")
    by_id = {c.get("id"): c for c in checks}
    criteria = state.get("criteria") or report.get("criteria") or []
    identifiers = list(dict.fromkeys([c.get("id") for c in criteria] + list(by_id)))
    for identifier in identifiers:
        check = by_id.get(identifier)
        result = "не выполнена" if check is None else "OK" if check.get("success") else "FAIL"
        detail = (check or {}).get("error") or ""
        lines.append("  {}: {}{}".format(_text(identifier), result, " — " + _text(detail) if detail else ""))
    if not identifiers:
        lines.append("  Проверки ещё не записаны.")
    if report.get("remaining_checks") and not stale:
        lines.append("Требуют подтверждения: " + _text(", ".join(map(str, report["remaining_checks"])), 1200))
    changed = report.get("changed_objects", [])
    lines.append("Изменения: " + ("" if changed else "не записаны"))
    lines.extend("  " + _text(obj) for obj in changed)
    errors = [report[key] for key in ("error", "diagnostics_error") if report.get(key)]
    errors.extend(report.get("hook_errors", []))
    lines.append("Ошибки: " + ("" if errors else "не записаны"))
    lines.extend("  " + _text(error, 1200) for error in errors)
    if report.get("continuation"):
        lines.append("Продолжение: " + _text(report["continuation"]))
    lines.append("/continue {} — контекст следующего запроса; /resume {} — выполнить продолжение остановленной задачи.".format(
        state["task_id"], state["task_id"]))
    return "\n".join(lines)


def show_task(project, selector=None):
    return format_task(load_task(project, resolve_task_id(project, selector)))


def interactive_result(report):
    """Render native observations and acceptance evidence without another model call."""
    if report.get("proposal") or report.get("question") or report.get("phase") == "paused":
        from .cli import _human_summary
        return _human_summary(report)
    if report.get("success"):
        title = "Результат проверки" if report.get("read_only") else "Задача выполнена и проверена"
    else:
        title = "Задача остановлена · " + str(report.get("phase", "unknown"))
    lines = [title]
    failed = [check for check in (report.get("readiness") or {}).get("checks", [])
              if check.get("status") == "fail" or check.get("name") == "pending"]
    if report.get("phase") == "readiness" and failed:
        for check in failed:
            lines.append(_text("{} · {}".format(check.get("name"), check.get("message")), 1200))
    elif report.get("error"):
        lines.append(_text(report["error"], 1200))
    for path in report.get("changed_objects", []):
        lines.append("  Изменён объект · " + _text(path, 500))
    if report.get("partial_changes"):
        lines.append("Часть изменений уже применена. Перед продолжением проверьте указанные объекты.")
    if report.get("read_only"):
        seen = set()
        for reply in report.get("result", {}).get("commands", []):
            if not reply.get("success") or reply.get("skipped"):
                continue
            data = reply.get("data", {})
            text = json.dumps(data, ensure_ascii=False, indent=2)
            if text in seen:
                continue
            seen.add(text)
            if isinstance(data, dict) and isinstance(data.get("actors"), list):
                actors = data["actors"]
                lines.append("Акторов найдено · " + str(data.get("total", len(actors))))
                for actor in actors[:12]:
                    lines.append("  " + _text(actor.get("label") or actor.get("name")) + " · " +
                                 _text(actor.get("class", "")) + " · " + _text(actor.get("location", "—")) + " см")
                    for field in ("path", "rotation", "scale", "static_mesh", "tags"):
                        if field in actor:
                            lines.append("    " + field + " · " + _text(actor[field], 500))
                if len(actors) > 12 or data.get("truncated"):
                    lines.append("  Показана часть списка. Полный ответ Unreal записан в журнале.")
            else:
                lines.append(text if len(text) <= 3000 else text[:3000] + "… (полный ответ в журнале)")
    checks = report.get("acceptance") or report.get("latest_acceptance") or []
    if report.get("acceptance_stale"):
        lines.append("Предыдущие проверки устарели после изменений. Нужна повторная проверка.")
        checks = []
    if checks:
        lines.append("Проверки · {} из {}".format(sum(bool(c.get("success")) for c in checks), len(checks)))
        for check in checks:
            if not check.get("success"):
                lines.append("  Не подтверждено · " + _text(check.get("description", check.get("id"))))
                if "expected" in check:
                    lines.append("  Ожидалось " + _text(check["expected"]) + ", получено " + _text(check.get("actual")))
    if report.get("visual_review", {}).get("image_path"):
        lines.append("Снимок · " + report["visual_review"]["image_path"])
    if report.get("control", {}).get("pending_requests"):
        lines.append("Нет подтверждения от Unreal. До сверки результата не повторяйте изменения.")
    if report.get("task_id"):
        lines.append("Шагов {} · запросов к модели {} · {} с · /show {}".format(
            report.get("steps", 0), report.get("model_metrics", {}).get("requests", 0),
            report.get("elapsed_seconds", 0), report["task_id"]))
    if report.get("audit_path"):
        lines.append("Журнал · " + report["audit_path"])
    return "\n".join(lines)
