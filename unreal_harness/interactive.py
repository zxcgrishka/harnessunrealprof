"""Persistent, guided entry point for people using the harness locally."""
import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .providers import connection_settings, list_models
from .health import inspect_project, summarize, diagnose
from .task_store import list_tasks
from .task_history import format_tasks, show_task, resolve_task_id, interactive_result
from .permissions import MODES
from .project_setup import distribution_root, needs_native, ensure_native
from .execution import commandlet_session, FileExecutionTransport
from .compatibility import validate_runtime
from .model_profile import profile as validate_profile
from .build_info import HOST_BUILD

ROOT = Path(__file__).resolve().parents[1]
_PKG_DIR = Path(__file__).resolve().parent


def _module_versions():
    return {p.name: p.stat().st_mtime_ns for p in _PKG_DIR.glob("*.py")}


_LAST_VERSIONS = _module_versions()


def _reload_if_changed():
    global _LAST_VERSIONS
    current = _module_versions()
    if current == _LAST_VERSIONS:
        return
    import importlib
    importlib.invalidate_caches()
    order = ("build_info", "model_profile", "action_contract", "compatibility", "observability", "comparisons", "acceptance", "graph_context", "policy",
             "skills", "hooks", "context", "dimensions",
             "fast_path", "scene_plan", "blueprint_plan", "control", "guidance", "protocol",
             "recovery", "catalog_budget", "authoring_tools", "behavior_ir", "project_state", "dependency_plan",
             "task_evidence", "play_readiness", "session_context", "transitions", "conversation", "prompt_plan",
             "authoring_session", "read_progress", "decision_review", "providers", "progress_guard", "work_plan", "task_agent", "cli")
    for name in order:
        module = sys.modules.get("unreal_harness." + name)
        if module is not None:
            importlib.reload(module)
    _LAST_VERSIONS = current
    from .build_info import HOST_BUILD as current_build
    print("  Обновлены модули харнесса · build " + current_build["build"], flush=True)


def config_path():
    base = Path(os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "UnrealHarness" / "settings.json"


def load_settings():
    path = config_path()
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("Неверный формат настроек: " + str(path))
    for key in ("project", "endpoint", "model", "editor"):
        if key in data and not isinstance(data[key], str):
            raise ValueError("Неверный параметр настроек: " + key)
    if type(data.get("auto_editor", True)) is not bool:
        raise ValueError("auto_editor должен быть boolean")
    if 'model_profile' in data:
        data['model_profile'] = validate_profile(data['model_profile'])
    return {key: data[key] for key in ("project", "endpoint", "model", "editor", "auto_editor", "model_profile") if key in data}


def save_settings(settings):
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    persisted = {key: settings[key] for key in ("project", "endpoint", "model", "editor", "auto_editor", "model_profile") if key in settings}
    if 'model_profile' in persisted:
        persisted['model_profile'] = validate_profile(persisted['model_profile'])
    temporary.write_text(json.dumps(dict(persisted, version=1), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def project_file(value):
    path = Path(value.strip().strip('"')).expanduser().resolve()
    candidates = list(path.glob("*.uproject")) if path.is_dir() else [path]
    if len(candidates) != 1 or not candidates[0].is_file() or candidates[0].suffix.lower() != ".uproject":
        raise ValueError("Выберите существующий .uproject или папку с одним проектом.")
    data = json.loads(candidates[0].read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError(".uproject должен содержать JSON object")
    association = str(data.get("EngineAssociation", ""))
    if association[:1].isdigit() and association.split(".")[:2] != ["5", "8"]:
        raise ValueError("Нужен проект Unreal 5.8.")
    return str(candidates[0])


def discover_projects():
    candidates = list(Path.cwd().glob("*.uproject"))
    candidates += list((Path.home() / "Documents/Unreal Projects").glob("*/*.uproject"))
    return sorted({str(path.resolve()) for path in candidates})


def default_editor():
    explicit = os.environ.get("UNREAL_EDITOR")
    candidates = [Path(explicit)] if explicit else []
    base = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Epic Games"
    candidates += sorted(base.glob("UE_5.8*/Engine/Binaries/Win64/UnrealEditor.exe"))
    return str(next((path for path in candidates if path.is_file()), ""))


def prompt(label, default=""):
    value = input(label + (" [" + default + "]" if default else "") + ": ").strip()
    return value or default


def configure(settings):
    updated = dict(settings)
    print("\nНастройка. Enter оставляет значение в скобках; Ctrl+C отменяет.")
    projects = discover_projects()
    for index, project in enumerate(projects, 1):
        print(str(index) + ". " + project)
    default = updated.get("project") or (projects[0] if len(projects) == 1 else "")
    while True:
        value = prompt("Проект: номер или путь к .uproject", default)
        try:
            updated["project"] = project_file(projects[int(value) - 1] if value.isdigit() and 1 <= int(value) <= len(projects) else value)
            break
        except (ValueError, OSError) as exc:
            print(str(exc))
    while True:
        endpoint = prompt("API модели (base URL)", updated.get("endpoint") or connection_settings()[0])
        try:
            selected_endpoint = connection_settings(endpoint)[0]
            if selected_endpoint != (updated.get("endpoint") or connection_settings()[0]):
                updated["api_key"] = ""
                print("API изменён. Укажите ключ нового провайдера через /key.")
            updated["endpoint"] = selected_endpoint
            break
        except (ValueError, RuntimeError) as exc:
            print(str(exc))
    try:
        models = list_models(endpoint=updated["endpoint"], api_key=updated.get("api_key"), timeout=3)
        for index, model in enumerate(models, 1):
            print(str(index) + ". " + model)
    except (ValueError, OSError, RuntimeError) as exc:
        models = []
        print("API пока недоступен: " + str(exc))
        print("Можно сохранить настройки сейчас и подключиться позже через /setup.")
    default = updated.get("model") or os.environ.get("UNREAL_HARNESS_LLM_MODEL", "") or (models[0] if len(models) == 1 else "")
    value = prompt("Модель: номер или точный model ID (можно позже)", default)
    updated["model"] = models[int(value) - 1] if value.isdigit() and 1 <= int(value) <= len(models) else value
    editor = prompt("UnrealEditor: путь (пусто — запуск вручную)", updated.get("editor") or default_editor()).strip('"')
    if editor and not Path(editor).is_file():
        raise ValueError("UnrealEditor не найден: " + editor)
    updated["editor"] = editor
    updated["auto_editor"] = prompt("Открывать Unreal автоматически? да/нет", "да" if updated.get("auto_editor", True) else "нет").lower() in {"да", "yes", "y", "д"}
    save_settings(updated)
    print("Настройки сохранены: " + str(config_path()))
    print('Профиль модели: /profile; изменение: /profile ПАРАМЕТР JSON_ЗНАЧЕНИЕ')
    return updated


def editor_running(project):
    if os.name != "nt":
        result = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True, timeout=10)
        if result.returncode:
            raise RuntimeError("Не удалось проверить процессы Unreal.")
        target = str(Path(project).resolve())
        return any("UnrealEditor" in row and target in row for row in result.stdout.splitlines())
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new(); @(Get-CimInstance Win32_Process -Filter \"Name='UnrealEditor.exe'\" | Select-Object -ExpandProperty CommandLine) | ConvertTo-Json -Compress"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError("Не удалось проверить процессы Unreal. Откройте Editor вручную или используйте --no-editor.")
    rows = json.loads(result.stdout.strip() or "[]")
    rows = [rows] if isinstance(rows, str) else rows or []
    target = str(Path(project).resolve()).replace("/", "\\").casefold()
    return any(isinstance(row, str) and target in row.replace("/", "\\").casefold() for row in rows)


def open_editor(settings):
    project = project_file(settings["project"])
    if editor_running(project):
        print("Этот проект уже открыт в Unreal.")
    else:
        editor = settings.get("editor") or default_editor()
        if not editor or not Path(editor).is_file():
            raise ValueError("Укажите UnrealEditor в /setup или откройте проект вручную.")
        subprocess.Popen([editor, project], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        print("Unreal запускается. Ожидаю подтверждения watcher…", flush=True)
    confirm_watcher(settings)
    print("Watcher ответил для выбранного проекта. Готовность карты проверяется перед задачей.")


def confirm_watcher(settings):
    timeout = settings.get('model_profile', {}).get('unreal_timeout', 120)
    root = Path(project_file(settings['project'])).parent
    reply = FileExecutionTransport(root, timeout=timeout).submit({'commands': [
        {'id': 'setup_ready', 'action': 'system.capabilities', 'arguments': {}}]})
    commands = reply.get('commands', [])
    if (not reply.get('success') or len(commands) != 1 or commands[0].get('id') != 'setup_ready'
            or commands[0].get('success') is not True or commands[0].get('skipped')
            or not isinstance(commands[0].get('data'), dict) or not commands[0]['data'].get('actions')):
        raise RuntimeError('Watcher не подтвердил готовность выбранного проекта.')
    validate_runtime(commands[0]['data'])
    return commands[0]['data']


def readiness_report(settings, *, timeout=3):
    """Separate process, watcher, discovery and untested inference without generation."""
    running = False
    try:
        running = editor_running(settings['project'])
        process = {'name': 'editor_process', 'status': 'pass' if running else 'warning',
                   'message': 'Selected project process found' if running else 'Selected project process not found'}
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        process = {'name': 'editor_process', 'status': 'warning', 'message': str(exc)}
    def watcher_transport(*args, **kwargs):
        if not running:
            raise RuntimeError('Watcher not probed because the selected Editor process was not confirmed.')
        return FileExecutionTransport(*args, **kwargs)
    report = diagnose(settings['project'], endpoint=settings.get('endpoint'), model=settings.get('model'),
                      api_key=settings.get('api_key'), timeout=timeout,
                      transport_factory=watcher_transport, models_loader=list_models)
    report['checks'].insert(0, process)
    report['checks'].append({'name': 'inference', 'status': 'warning',
                             'message': 'Untested. Model listing and watcher readiness do not prove generation or context capacity. No inference request submitted.'})
    return report


def install_runtime(settings):
    root = distribution_root()
    installer = root / "scripts/install.py"
    project = project_file(settings["project"])
    if editor_running(project):
        raise ValueError("Перед установкой закройте Unreal, затем выполните /install.")
    with commandlet_session(Path(project).parent, recover_read_only=True):
        _install_files(settings, project, installer, root)
        ensure_native(settings, settings.get("editor") or default_editor(), config_path().parent / "cache/plugins")
    print("Проект подготовлен: runtime, плагины и C++-модуль установлены.")


def _install_files(settings, project, installer, root):
    if (Path(project).parent / "Content/Python/execute_actions.py").exists():
        updated = subprocess.run([sys.executable, str(installer), "--project", project, "--runtime-only"], cwd=root, timeout=120)
        if updated.returncode:
            raise RuntimeError("Не удалось обновить runtime; детали выше.")
    arguments = [sys.executable, str(installer), "--project", project, "--enable-plugins"]
    result = subprocess.run(arguments, cwd=root, timeout=120)
    if result.returncode:
        raise RuntimeError("Установка не завершена. Исходные конфликты сохраняются; детали выше.")


def prepare_project(settings, *, start_editor=False):
    """Check installation without modifying project files."""
    root, checks = inspect_project(settings["project"])
    failures = [check for check in checks if check["status"] == "fail"]
    # Task preparation never installs files or enables plugins. /install is explicit.
    if failures:
        print(summarize({"project": str(root), "checks": checks, "offline": True, "success": False}))
        print("Подготовьте проект явно через /install при закрытом Editor.")
        return False
    if start_editor:
        open_editor(settings)
    return True


HELP = """Пишите задачу обычными словами и нажимайте Enter.
/new        начать новую задачу без предыдущего контекста
/tasks      список задач
/show [ID]  ход, проверки и изменения задачи (без ID — последняя)
/why [ID]   объяснить результат по журналу выбранной или последней задачи
/continue ID выбрать контекст для следующего запроса без запуска действий
/next [ID]  перейти к следующему этапу с обязательной повторной проверкой текущего
/memory     постоянная память; /memory запрос — поиск наблюдений
/context [ID]  бюджет и состав последнего запроса модели
/skills [on|off]  список скиллов проекта или переключение в сеансе
/hooks [путь|off|reset]  показать, подключить доверенный JSON или отключить хуки
/diagnose   отчёт о последней остановленной задаче; /diagnose ID — о конкретной
/resume ID  продолжить остановленную задачу
дальше      возобновить выбранную остановленную задачу
/answer ID ТЕКСТ  ответить на уточняющий вопрос агента
/pause ID   запросить паузу задачи, запущенной в другом окне
/plan ЗАДАЧА  осмотреть проект и показать первый пакет изменений без применения
/permissions [review|auto|plan|read-only]  показать или изменить режим сеанса
/setup      изменить проект, API, модель и запуск Unreal
/profile    параметры модели; /profile ПАРАМЕТР JSON_ЗНАЧЕНИЕ — изменить
/probe      проверить фактическое соблюдение JSON Schema сервером
/model-info выделенный контекст, квантизация и возможности LM Studio (только GET)
/key        ввести API-ключ скрыто, только для текущего сеанса
/status     проверить файлы проекта и доступность API
/editor     открыть Unreal (сервер модели запускается отдельно)
/delete МЕТКА  удалить один актор с точной меткой после подтверждения
/install    установить runtime в закрытый проект
/recover    обработать полученный ответ или снять зависший запрос на чтение при закрытом Unreal
/help       эта справка
/exit       выйти"""


def show_progress(event):
    kind = event.get("kind")
    if kind in {"prompt_plan", "prompt_progress"}:
        from .task_history import format_prompt_plan
        if kind == "prompt_plan":
            print(format_prompt_plan(event["plan"]), flush=True)
        else:
            items = event["plan"]["items"]
            done = sum(item["status"] == "verified" for item in items)
            print(f"  Выполнено задач · {done} из {len(items)}", flush=True)
        return
    if kind in {"plan_published", "plan_progress"}:
        plan = event["plan"]
        if len(plan["items"]) == 1 and plan["items"][0]["title"] == "Verify requested outcome":
            return
        print(f"  План · версия {plan['revision']}", flush=True)
        for number, item in enumerate(plan["items"], 1):
            label = {"active": "в работе", "planned": "ожидает", "verified": "проверено"}[item["status"]]
            title = " ".join(item["title"].split())[:200]
            print(f"  {number}. {title} · {label}", flush=True)
        if plan.get('automatic'):
            from .work_plan import progress_summary
            summary = progress_summary(plan)
            if summary['behavior_total']:
                print(f"  Проверки подготовки · {summary['technical_verified']}/{summary['technical_total']} · "
                      f"проверки поведения · {summary['behavior_verified']}/{summary['behavior_total']}", flush=True)
        return
    if kind == "skill_selection":
        for skill in event["active"]:
            print("  Скилл · " + skill["name"], flush=True)
        for name, reason in event["skipped"].items():
            print(f"  Пропущен скилл {name} · {reason}", flush=True)
        return
    if kind == "host_build" and event.get("task_id"):
        print("  Задача " + event["task_id"], flush=True)
    elif kind == "project_instructions":
        print("  Правила проекта · " + event["source"] + " · " + event["sha256"][:12], flush=True)
    elif kind == "model_request":
        print("  Модель обдумывает следующий шаг…", flush=True)
    elif kind == "model_service_retry":
        print(f"  API временно недоступен (HTTP 503). Повтор {event['attempt']}/2 через {event['delay']} с…", flush=True)
    elif kind == "model_format_retry":
        print("  API вернул HTTP 400. Повторяю запрос в формате JSON с локальной проверкой.", flush=True)
    elif kind == "inspection_repeated":
        print("  Пропускаю повторные проверки. Использую уже собранные данные…", flush=True)
    elif kind == "context_compaction" and event.get("reason") == "pre_request_budget":
        print("  Сокращаю наблюдения перед отправкой, чтобы оставить место для ответа…", flush=True)
    elif kind == "context_compaction":
        print("  Ответ не поместился в контекст модели. Сокращаю наблюдения и повторяю запрос…", flush=True)
    elif kind == "spatial_plan":
        print(f"  Пространственный план · групп {event['groups']} · пакетов команд {event['batches']}", flush=True)
    elif kind == 'milestone_verification':
        target = event['objective']
        title = ' '.join(target['title'].split())[:160]
        if 'first_step' in target:
            title += f" · Play {target['first_step']}–{target['last_step']} из {target['scenario_size']}"
        purpose = {'implement_behavior': 'Реализация поведения', 'prepare_asset': 'Подготовка объекта',
                   'verify_outcome': 'Итоговая проверка'}.get(target.get('intent'), 'Подзадача')
        print(f"  {purpose} {target['number']}/{target['total']} · {title}", flush=True)
    elif kind == 'behavior_proposal':
        program = event['program']
        print(f"  Граф {program['blueprint']} · узлов в описании {len(program['nodes'])}", flush=True)
    elif kind == 'graph_readback':
        print(f"  Структура графа проверена · {event['blueprint']}", flush=True)
    elif kind == 'behavior_rejected':
        print(f"  Требуется уточнение графа · {event['error']}", flush=True)
    elif kind == 'play_checkpoint':
        outcome = 'пройдена' if event['success'] else 'не пройдена'
        print(f"  Промежуточная проверка Play до шага {event['end']} · {outcome}", flush=True)
    elif kind == 'authoring_focus':
        print(f"  {event['steps_without_progress']} шагов без новых изменений или пройденных проверок. "
              "Приостанавливаю общий поиск и справку.", flush=True)
    elif kind == "decision_review":
        print("  Сверяю причину остановки с результатами проверок и доступными действиями…"
              if event['reason'] == 'unsupported' else
              "  Этот осмотр уже выполнен. Передаю модели найденные данные…", flush=True)
    elif kind == "execution_budget_extended":
        print(f"  Unreal подтвердил новые изменения · лимит шагов увеличен до {event['limit']}", flush=True)
    elif kind == "visual_review_policy" and event['policy']['status'] == 'unavailable':
        print("  Визуальная проверка недоступна · " + event['policy']['reason'], flush=True)
    elif kind == "spatial_outcome":
        print("  Проверка результата · " + event['review']['reason'], flush=True)
    elif kind == "discovery_focus":
        print(f"  Справка приостановлена · {event['used']}/{event['limit']}. "
              "Перехожу к проверке фактов или выполнению шага.", flush=True)
    elif kind == "tool_help":
        print("  Справка harness: " + event["query"], flush=True)
    elif kind == "recovery_started":
        print("  Восстановление · {} · {}/{} · {}".format(event.get('domain', ''),
              event.get('domain_attempt', event['attempt']), event.get('limit', 3),
              event["failure"]["category"]), flush=True)
    elif kind == "recovery_decision":
        print("  Новый подход: " + event["decision"].get("reason", event["decision"].get("strategy", "")), flush=True)
    elif kind == "probe_revision":
        print("  Уточняю способ проверки: " + event["criterion_id"], flush=True)
    elif kind == "model_validation_error":
        detail = event.get("issues", [])
        message = detail[0]["error"] if detail else event["error"]
        print("  " + ("Исправляю ответ модели: " if event.get("will_retry") else "Модель не исправила ответ: ") + message[:240], flush=True)
    elif kind == "unreal_request":
        document = event["document"]
        print("  " + ("Проверка плана" if document.get("dry_run") else "Unreal") + ": " +
              ", ".join(command["action"] for command in document["commands"]), flush=True)
    elif kind == "task_preparation" and event["preparation"].get("criteria"):
        print("  Как проверю результат:", flush=True)
        for criterion in event["preparation"]["criteria"]:
            print("    · " + criterion["description"], flush=True)
    elif kind == "verification":
        for check in event["checks"]:
            print("  {} {}".format("✓" if check["success"] else "×", check["description"]), flush=True)
    elif kind == "viewport_vlm_review":
        review = event.get("review") or {}
        print("  Визуальная проверка вьюпорта (VLM): " + review.get("verdict", "") + " — " + review.get("reason", ""), flush=True)
    elif kind == "agent_step" and event.get("step", {}).get("reason"):
        print("  " + event["step"]["reason"], flush=True)


def launch(argv=None, *, cli_main=None):
    custom_cli = cli_main is not None
    from .cli import main
    cli_main = cli_main or main
    parser = argparse.ArgumentParser(prog="unreal-harness start", description="Открыть интерактивный Harness")
    parser.add_argument("--project")
    parser.add_argument("--endpoint")
    parser.add_argument("--model")
    parser.add_argument("--no-editor", action="store_true")
    parser.add_argument("--mcp-config", help="Явно выбранная конфигурация доверенных MCP-серверов")
    parser.add_argument("--setup", action="store_true")
    args = parser.parse_args(argv)
    print("\nUnreal Harness — интерактивный CLI\n")
    print('Harness: ' + HOST_BUILD['package_path'] + ' (build ' + HOST_BUILD['build'] + ')')
    try:
        try:
            settings = load_settings()
        except (ValueError, OSError) as exc:
            print("Не удалось прочитать настройки: " + str(exc) + ". Настроим CLI заново.")
            settings = {}
        for name in ("project", "endpoint", "model"):
            if getattr(args, name):
                settings[name] = getattr(args, name)
        if args.setup or not settings.get("project"):
            settings = configure(settings)
        settings["project"] = project_file(settings["project"])
    except (EOFError, KeyboardInterrupt):
        print("Настройка отменена.")
        return 0
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print("Ошибка настройки: " + str(exc))
        print("Повторите запуск с start --setup для изменения настроек.")
        return 2
    print("Проект: " + settings["project"])
    print("Модель: " + (settings.get("model") or "не выбрана — /setup"))
    print("API: " + (settings.get("endpoint") or connection_settings()[0]))
    try:
        prepare_project(settings, start_editor=False)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print("Подготовка: " + str(exc))
    print("\n" + HELP)
    session = None
    permissions = "review"
    hook_options = []
    skills_enabled = True
    while True:
        try:
            task = input("\n[{}{}] Вы> ".format(permissions, " · " + session[:8] if session else "")).strip()
            if not task:
                continue
            if task in {"/exit", "/quit"}:
                return 0
            if task == "/help":
                print(HELP)
                continue
            if task == "/context" or task.startswith("/context "):
                from .task_history import context_report
                print(context_report(settings["project"], task[8:].strip() or None))
                continue
            if task == "/skills" or task.startswith("/skills "):
                from .skills import SkillRegistry
                option = task[7:].strip()
                if option not in {"", "on", "off"}:
                    raise ValueError("/skills [on|off]")
                if option:
                    skills_enabled = option == "on"
                registry = SkillRegistry(settings["project"])
                print("Скиллы проекта " + ("включены" if skills_enabled else "отключены"))
                for item in registry.skills.values():
                    print(f"${item.name} · {item.description} · " + (", ".join(item.keywords) or "явный вызов"))
                for name, reason in registry.errors.items():
                    print(f"{name} · {reason}")
                continue
            if task == "/hooks" or task.startswith("/hooks "):
                from .hooks import Hooks
                value = task[6:].strip().strip('"')
                if value in {"off", "reset"}:
                    hook_options = ["--no-hooks"] if value == "off" else []
                elif value:
                    path = str(Path(value).expanduser().resolve())
                    selected_hooks = Hooks.from_file(path)
                    hook_options = ["--hooks", path, "--hooks-digest", selected_hooks.digest()]
                if not hook_options:
                    print("Новые задачи без хуков. /resume использует сохранённые доверенные настройки.")
                elif hook_options == ["--no-hooks"]:
                    print("Хуки отключены, включая /resume.")
                else:
                    print("Локальные обработчики · " + hook_options[1])
                    for hook in sorted(selected_hooks.entries, key=lambda h: h.get("priority", 0)):
                        print(f"{hook['event']} · {hook['name']} · {hook.get('priority', 0)} · {hook.get('failure_policy', 'stop')}")
                continue
            if task == "/permissions" or task.startswith("/permissions "):
                requested = task[len("/permissions"):].strip()
                if requested and requested not in MODES:
                    print("Режимы: " + ", ".join(MODES))
                    continue
                permissions = requested or permissions
                print("Режим сеанса: " + permissions)
                continue
            mode = permissions
            if task == "/plan" or task.startswith("/plan "):
                task = task[len("/plan"):].strip()
                if not task or task.startswith("/") or permissions == "read-only":
                    print("Использование: /plan ЗАДАЧА в режиме review, auto или plan")
                    continue
                mode = "plan"
            if task == "/new":
                session = None
                print("Контекст очищен.")
                continue
            if task == "/setup":
                settings = configure(settings)
                session = None
                hook_options = []
                prepare_project(settings, start_editor=False)
                continue
            if task == "/editor":
                prepare_project(settings, start_editor=True)
                continue
            if task == "/key":
                settings["api_key"] = getpass.getpass("API-ключ (пусто — очистить): ")
                print("Ключ задан только для этого сеанса и не сохраняется в настройках.")
                continue
            if task == "/recover":
                project = project_file(settings["project"])
                recovery = FileExecutionTransport(Path(project).parent).recover_pending(
                    discard_read_only=not editor_running(project))
                if recovery["status"] == "idle":
                    print("Ожидающих запросов нет.")
                else:
                    print("Канал Unreal разблокирован. Архив · " + recovery["archive"])
                continue
            if task == "/install":
                install_runtime(settings)
                continue
            if task == "/tasks":
                print(format_tasks(list_tasks(settings["project"]), active=session))
                continue
            if task.startswith("/pause "):
                from .session_control import request_pause
                selected = resolve_task_id(settings["project"], task[len("/pause "):].strip())
                request_pause(settings["project"], selected)
                print("Запрошена пауза после текущей операции. /show " + selected)
                continue
            if task == "/show" or task.startswith("/show "):
                print(show_task(settings["project"], task[len("/show"):].strip() or None))
                continue
            if task == "/why" or task.startswith("/why "):
                from .conversation import subject
                from .task_evidence import format_evidence
                selected = resolve_task_id(settings["project"], task[len("/why"):].strip() or session)
                print(format_evidence(subject(settings["project"], selected)))
                continue
            if task == "/continue" or task.startswith("/continue "):
                from .task_store import load_task
                selector = task[len("/continue"):].strip()
                if not selector:
                    raise ValueError("Использование: /continue ID (см. /tasks)")
                selected = resolve_task_id(settings["project"], selector)
                saved = load_task(settings["project"], selected)
                session = saved["task_id"]
                print("Контекст выбран: " + session + ". Напишите следующий запрос; действия пока не запускались.")
                continue
            if task == "/diagnose" or task.startswith("/diagnose "):
                from .diagnostics import diagnose_task
                print(json.dumps(diagnose_task(settings["project"], task[len("/diagnose"):].strip() or None), ensure_ascii=False, indent=2))
                continue
            if task == "/memory" or task.startswith("/memory "):
                from .memory import ProjectMemory
                from .task_store import import_checkpoints
                memory = ProjectMemory(settings["project"])
                if memory.needs_import():
                    import_checkpoints(settings["project"], memory)
                print(json.dumps({"stats": memory.stats(), "context": memory.recall(task[len("/memory"):].strip())}, ensure_ascii=False, indent=2))
                continue
            if task == "/status":
                print(summarize(readiness_report(settings)))
                continue
            if task == '/model-info':
                from .providers import model_info
                print(json.dumps(model_info(endpoint=settings.get('endpoint'), model=settings.get('model'), api_key=settings.get('api_key')), ensure_ascii=False, indent=2))
                continue
            if task == '/probe':
                from .providers import OpenAICompatiblePlanner
                planner = OpenAICompatiblePlanner(endpoint=settings.get('endpoint'), model=settings.get('model'),
                                                  api_key=settings.get('api_key'), profile=settings.get('model_profile'))
                print(json.dumps(planner.probe_capabilities(refresh=True), ensure_ascii=False, indent=2))
                continue
            if task == '/profile' or task.startswith('/profile '):
                current = validate_profile(settings.get('model_profile'))
                parts = task.split(maxsplit=2)
                if len(parts) == 3:
                    value = json.loads(parts[2])
                    if parts[1] == 'catalog_size':
                        current['catalog_mode'] = 'fixed'
                    if parts[1] == 'max_commands':
                        current['max_commands_mode'] = 'fixed'
                    current = validate_profile(dict(current, **{parts[1]: value}))
                    settings['model_profile'] = current
                    save_settings(settings)
                    print('Профиль сохранён.')
                elif len(parts) != 1:
                    raise ValueError('Использование: /profile ПАРАМЕТР JSON_ЗНАЧЕНИЕ')
                print(json.dumps(current, ensure_ascii=False, indent=2))
                continue
            delete_request = re.fullmatch(r'(?:удали\s+(?:актор|объект)|delete\s+(?:actor|object))\s+(.+)', task, re.I)
            if task == '/delete' or task.startswith('/delete ') or delete_request:
                if mode in {"plan", "read-only"}:
                    print("В этом режиме удаление запрещено.")
                    continue
                label = (delete_request.group(1) if delete_request else task[len('/delete'):]).strip().strip('"«»')
                if not label:
                    print('Использование: /delete <точная метка актора>')
                    continue
                if prepare_project(settings, start_editor=settings.get("auto_editor", True) and not args.no_editor):
                    cli_main(["delete-actor", "--project", settings["project"], "--actor-label", label,
                              "--timeout", str(settings.get('model_profile', {}).get('unreal_timeout', 120))])
                continue
            turn_session = session
            if task == '/next' or task.startswith('/next '):
                selector = task[len('/next'):].strip()
                if selector:
                    turn_session = resolve_task_id(settings['project'], selector)
                task = '/next'
            elif task.startswith("/") and not task.startswith(("/resume ", "/answer ")):
                print("Неизвестная команда. /help — справка.")
                continue
            if task == '/next' or not task.startswith('/'):
                from .conversation import route
                turn = route(settings['project'], turn_session, task, mode)
                if turn.intent == 'answer':
                    print(turn.message)
                    continue
                if turn.intent == 'resume':
                    print("Продолжаю сохранённую задачу · " + turn.task_id)
                    task = "/resume " + turn.task_id
                elif turn.intent == 'advance':
                    turn_session = turn.task_id
                    print("Перехожу к следующему этапу. Автоматические проверки сохранены.")
            if not settings.get("model"):
                print("Сначала выберите модель через /setup.")
                continue
            from .policy import infer_read_only
            auto_start = (settings.get("auto_editor", False) and not args.no_editor
                          and mode in {"auto", "review"} and not task.startswith("/") and not infer_read_only(task))
            if not prepare_project(settings, start_editor=auto_start):
                continue
            models = list_models(endpoint=settings.get("endpoint"), api_key=settings.get("api_key"), timeout=3)
            if settings["model"] not in models:
                print("Выбранная модель отсутствует в API. Выполните /setup.")
                continue
            budgets = settings.get('model_profile', {})
            options = ["--project", settings["project"], "--model", settings["model"], "--permissions", mode,
                       "--timeout", str(budgets.get('unreal_timeout', 120)),
                       "--llm-timeout", str(budgets.get('timeout', 300)),
                       "--task-timeout", str(budgets.get('task_timeout', 900))]
            options.extend(hook_options)
            if args.mcp_config and mode in {'auto', 'review'}:
                options.extend(['--mcp-config', args.mcp_config])
            if not skills_enabled:
                options.append("--no-skills")
            if settings.get('model_profile'):
                options += ['--model-profile', json.dumps(settings['model_profile'])]
            if settings.get("endpoint"):
                options += ["--endpoint", settings["endpoint"]]
            if "api_key" in settings:
                options += ["--api-key", settings["api_key"]]
            captured = []
            def remember(result):
                if result.get("audit_path") and result.get("task_id"):
                    captured.append(result["task_id"])
            if not custom_cli:
                _reload_if_changed()
                from .cli import main as cli_main
            if task.startswith("/answer "):
                parts = task.split(maxsplit=2)
                if len(parts) != 3:
                    print("Использование: /answer ID ТЕКСТ")
                    continue
                selected = resolve_task_id(settings["project"], parts[1])
                command = ["resume", selected, "--answer", parts[2], *options]
            elif task.startswith("/resume "):
                selected = task[len("/resume "):].strip()
                if re.fullmatch(r"[a-f0-9]{1,31}", selected):
                    selected = resolve_task_id(settings["project"], selected)
                command = ["resume", selected, *options]
            else:
                command = ["ask", task, *options, *(["--session", turn_session] if turn_session else [])]
            cli_main(command, result_callback=remember, progress_callback=show_progress,
                     result_formatter=interactive_result, auto_save=True)
            if captured:
                session = captured[-1]
        except EOFError:
            return 0
        except KeyboardInterrupt:
            print("\nПрервано. Если задача была отправлена, проверьте /tasks и её результат перед повтором.")
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            print("Не удалось выполнить: " + str(exc))
            print("/status — диагностика; /setup — настройки. CLI остаётся открытым.")
