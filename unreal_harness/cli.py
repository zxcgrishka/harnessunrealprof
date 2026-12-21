"""Command line interface for deterministic Unreal action documents."""
from __future__ import annotations

import argparse
import json
import sys
import uuid
import math
from pathlib import Path
from typing import Any, Callable, Sequence

from .agent import AgentRun
from .task_agent import TaskAgent
from .model_profile import DEFAULTS as PROFILE_DEFAULTS
from .permissions import MODES
from .observability import redact
from .hooks import Hooks
from .task_store import list_tasks, load_task
from .execution import FileExecutionTransport
from .providers import OpenAICompatiblePlanner, ProviderError, list_models
from .health import diagnose, summarize, inspect_project

def _json_value(value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError("value must be valid JSON") from exc


def _vector(value: str) -> list[float]:
    parsed = _json_value(value)
    if not isinstance(parsed, list) or len(parsed) != 3 or not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in parsed):
        raise argparse.ArgumentTypeError("vector must be a JSON array of three numbers")
    return parsed


def _positive_timeout(value):
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a finite positive number") from exc
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("timeout must be a finite positive number")
    return number


def _command(action: str, arguments: dict[str, Any], ident: str) -> dict[str, Any]:
    return {"id": ident, "action": action, "depends_on": [], "arguments": arguments}


def build_document(args: argparse.Namespace) -> dict[str, Any]:
    """Build an actions document without contacting Unreal."""
    if args.command == "run-json":
        path = Path(args.document)
        try:
            document = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("cannot read JSON document {}: {}".format(path, exc)) from exc
        if not isinstance(document, dict) or not isinstance(document.get("commands"), list):
            raise ValueError("JSON document must be an object with a commands array")
        document = dict(document)
        document["run_id"] = str(uuid.uuid4())
        return document

    command_name = args.command
    if command_name == "capabilities":
        action, arguments = "system.capabilities", {}
    elif command_name == "verify-startup":
        action, arguments = "gameplay.verify_startup", {
            "world": args.world, "game_mode": args.game_mode, "pawn": args.pawn}
        if args.steps is not None:
            arguments["steps"] = args.steps
    elif command_name == "inspect-level":
        action = "level.inspect"
        arguments = {"limit": args.limit}
        if args.query is not None: arguments["query"] = args.query
        if args.class_name is not None: arguments["class"] = args.class_name
        if args.selected_only: arguments["selected_only"] = True
    elif command_name == "list-assets":
        action = "asset.search"
        arguments = {"path": args.path, "recursive": args.recursive, "limit": args.limit, "offset": args.offset}
        if args.query is not None: arguments["query"] = args.query
        if args.asset_class is not None: arguments["class"] = args.asset_class
    elif command_name == "spawn-actor":
        action = "level.spawn_actor"
        arguments = {"level": args.level, **({'asset': args.asset} if args.asset else {'class': args.actor_class}), "transform": {"location": args.location}}
        if args.rotation is not None: arguments["transform"]["rotation"] = args.rotation
        if args.scale is not None: arguments["transform"]["scale"] = args.scale
        if args.actor_label is not None: arguments["actor_label"] = args.actor_label
    elif command_name == "create-blueprint":
        action, arguments = "blueprint.create", {"folder": args.folder, "name": args.name, "parent_class": args.parent_class}
    elif command_name == "create-material":
        action, arguments = "material.create", {"folder": args.folder, "name": args.name, "base_color": args.base_color, "metallic": args.metallic, "roughness": args.roughness}
    elif command_name == "set-property":
        action, arguments = "level.set_actor_property", {"actor_label": args.actor_label, "property": args.property, "value": args.value}
    else:
        raise ValueError("unknown command: {}".format(command_name))
    commands = [_command(action, arguments, command_name.replace("-", "_"))]
    if getattr(args, "save", False) and action.startswith("level."):
        commands.append({"id": "save", "action": "project.save", "depends_on": [commands[-1]["id"]], "arguments": {"save_level": True, "save_assets": False}})
    return {"format_version": "1.0", "dry_run": False, "run_id": str(uuid.uuid4()), "commands": commands}


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project", required=True, help="Unreal project root or .uproject path")
    parser.add_argument("--timeout", type=_positive_timeout, default=120.0)


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m unreal_harness", description="Submit deterministic Unreal harness actions")
    sub = parser.add_subparsers(dest="command", required=True)
    from . import experiment_workspace, wasm_tools
    experiment_workspace.register(sub)
    wasm_tools.register(sub)
    p = sub.add_parser("start", help="Open guided interactive CLI with saved settings")
    p.add_argument("--project"); p.add_argument("--endpoint"); p.add_argument("--model")
    p.add_argument("--no-editor", action="store_true"); p.add_argument("--setup", action="store_true")
    def command(name: str) -> argparse.ArgumentParser:
        child = sub.add_parser(name); _common(child); return child

    startup = command("verify-startup")
    startup.set_defaults(timeout=120.0)
    startup.add_argument("--world", required=True, help="Exact current map object path")
    startup.add_argument("--game-mode", required=True, help="Expected GameMode class path")
    startup.add_argument("--pawn", required=True, help="Expected possessed Pawn class path")
    startup.add_argument("--steps", type=_json_value, help="Optional JSON array of Play test steps")
    command("capabilities")
    p = command("doctor"); p.set_defaults(timeout=5.0)
    p.add_argument("--offline", action="store_true"); p.add_argument("--json", action="store_true")
    p.add_argument("--endpoint"); p.add_argument("--model"); p.add_argument("--api-key")
    p = sub.add_parser("models", help="List model IDs without generating a plan")
    p.add_argument("--endpoint"); p.add_argument("--api-key"); p.add_argument("--json", action="store_true")
    p.add_argument("--timeout", type=_positive_timeout, default=5.0)
    p = command("inspect-level"); p.add_argument("--query"); p.add_argument("--class", dest="class_name"); p.add_argument("--selected-only", action="store_true"); p.add_argument("--limit", type=int, default=200)
    p = command("list-assets"); p.add_argument("--path", default="/Game"); p.add_argument("--recursive", action=argparse.BooleanOptionalAction, default=True); p.add_argument("--query"); p.add_argument("--class", dest="asset_class"); p.add_argument("--limit", type=int, default=200); p.add_argument("--offset", type=int, default=0)
    p = command("spawn-actor"); p.add_argument("--level", default="current")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument('--class', dest='actor_class'); source.add_argument('--asset')
    p.add_argument("--actor-label"); p.add_argument("--location", type=_vector, required=True); p.add_argument("--rotation", type=_vector); p.add_argument("--scale", type=_vector); p.add_argument("--save", action="store_true")
    p = command("delete-actor")
    target = p.add_mutually_exclusive_group(required=True)
    target.add_argument("--actor-label", help="Exact Outliner label (must be unique)")
    target.add_argument("--actor-path", help="Exact loaded actor object path")
    p = command("create-blueprint"); p.add_argument("--folder", required=True); p.add_argument("--name", required=True); p.add_argument("--parent-class", default="/Script/Engine.Actor"); p.add_argument("--save", action="store_true")
    p = command("create-material"); p.add_argument("--folder", required=True); p.add_argument("--name", required=True); p.add_argument("--base-color", type=_json_value, default=[1.0, 1.0, 1.0, 1.0]); p.add_argument("--metallic", type=float, default=0.0); p.add_argument("--roughness", type=float, default=0.5); p.add_argument("--save", action="store_true")
    p = command("set-property"); p.add_argument("--actor-label", required=True); p.add_argument("--property", required=True); p.add_argument("--value", type=_json_value, required=True); p.add_argument("--save", action="store_true")
    p = command("run-json"); p.add_argument("document")
    for name in ("ask", "resume", "chat"):
        p = command(name)
        if name == "ask":
            p.add_argument("--preview", action="store_true", help="Run the selected planner without applying any changes")
        if name == "resume":
            decision = p.add_mutually_exclusive_group()
            decision.add_argument("--approve-batch", help="Approve only the matching pending batch after fresh inspection")
            decision.add_argument("--answer", help="Answer a pending clarification and inspect the project again")
            decision.add_argument("--resolve-external", help="Operator-confirmed MCP outcome ID=applied or ID=not_applied")
        if name != "chat":
            p.add_argument("task" if name == "ask" else "task_id")
        p.add_argument("--model"); p.add_argument("--endpoint"); p.add_argument("--api-key")
        p.add_argument('--model-profile', type=_json_value, help='Validated local model profile JSON; interactive UI: /profile')
        output = p.add_mutually_exclusive_group()
        output.add_argument("--json", action="store_true", help="Print full machine-readable report instead of a summary")
        output.add_argument("--jsonl", action="store_true", help="Stream task events and the final report as JSON lines")
        p.add_argument("--permissions", choices=MODES, default="review", help="Operator policy for task-agent batches")
        p.add_argument("--system-policy", help="Explicit path to trusted operator SYSTEM.md")
        p.add_argument("--instruction-scope", action="append", default=[], help="Project directory whose AGENTS.md ancestors apply")
        p.add_argument("--team-json", type=_json_value, help="Reviewer assignments as a JSON array. Uses additional model requests.")
        p.add_argument('--mcp-config', help='Explicitly trusted local MCP server config (stdio)')
        p.add_argument('--observation-tool', action='append', default=[], help='Operator-selected .wasm/.wat observation transform')
        p.add_argument("--authority-json", help="Explicit task write scope JSON")
        p.add_argument("--no-project-instructions", action="store_true", help="Skip the Unreal project's AGENTS.md")
        p.add_argument("--read-only", action="store_true", help="Forbid any mutation or save in the generated plan")
        p.add_argument("--verify-json", help="Read-only verification document for tasks without automatic read-back")
        p.add_argument("--max-corrections", type=int, default=2, choices=range(3))
        p.add_argument("--llm-timeout", type=_positive_timeout, default=300.0, help="Timeout for each model request, separate from Unreal response timeout")
        p.add_argument("--max-steps", type=int, choices=range(2, 31), default=PROFILE_DEFAULTS['max_steps'])
        p.add_argument("--max-commands", type=int, choices=range(1, 201))
        p.add_argument("--task-timeout", type=_positive_timeout, default=900.0)
        hook_options = p.add_mutually_exclusive_group()
        hook_options.add_argument("--hooks", help="Explicit path to a trusted local lifecycle hook configuration")
        hook_options.add_argument("--no-hooks", action="store_true", help="Disable hooks including saved resume hooks")
        p.add_argument("--hooks-digest", help=argparse.SUPPRESS)
        p.add_argument("--no-skills", action="store_true", help="Skip project SKILL.md instructions")
        p.add_argument("--single-pass", action="store_true", help="Use the original single-plan workflow")
        if name in {"ask", "chat"}:
            p.add_argument("--session", help="Task ID providing context for a new request")
    p = command("tasks"); p.add_argument("--task-id"); p.add_argument("--json", action="store_true")
    p = command("pause"); p.add_argument("task_id", help="Request a pause at the next safe task boundary")
    p = command("diagnose"); p.add_argument("--task-id")
    p = command("memory")
    p.add_argument("--query", default=""); p.add_argument("--task-id")
    p.add_argument("--events", action="store_true"); p.add_argument("--import-checkpoints", action="store_true")
    p.add_argument("--field"); p.add_argument("--event-seq", type=int)
    p.add_argument("--archive", action="store_true", help="Search full archive or read a pageable event")
    p.add_argument("--offset", type=int, default=0)
    p.add_argument("--before-seq", type=int); p.add_argument("--kind")
    p.add_argument("--limit", type=int, choices=range(1, 51), default=10)
    return parser


def _ask_clarification(clarification: dict[str, Any]) -> bool:
    if not sys.stdin.isatty():
        return False
    question = clarification.get("question", "Please clarify the task")
    print(question, file=sys.stderr)
    options = clarification.get("options", [])
    for index, option in enumerate(options, 1):
        print("{}. {}".format(index, option), file=sys.stderr)
    try:
        answer = input("Answer (or blank to cancel): ").strip()
    except EOFError:
        return False
    if not answer:
        return False
    clarification["answer"] = answer
    return True

def _confirm_high_risk(summary: dict[str, Any]) -> bool:
    if not sys.stdin.isatty():
        return False
    print("High-risk actions:", file=sys.stderr)
    for command in summary["high_risk_commands"]:
        print("- {} {}".format(command.get("action"), json.dumps(command.get("arguments", {}), ensure_ascii=False)), file=sys.stderr)
    try:
        return input("Execute these actions? [y/N] ").strip().lower() in {"y", "yes"}
    except EOFError:
        return False


def _proposal_text(proposal):
    lines = ["Пакет " + proposal["batch_id"][:12]]
    if proposal.get("auto_save"):
        lines.append("Автосохранение включено для изменённых пакетов.")
    for command in proposal["commands"]:
        prefix = "Изменение" if command["id"] in proposal["write_ids"] else "Чтение"
        lines.append(prefix + " · " + json.dumps(command, ensure_ascii=False))
    lines.extend("Проверка · " + c["description"] for c in proposal["criteria"])
    return "\n".join(lines)


def _confirm_dirty_package(path):
    print(f"До начала задачи в {path} уже были несохранённые изменения.", file=sys.stderr)
    try:
        return input("Разрешить редактирование и сохранение этого пакета вместе с текущими правками "
                     "до конца этой попытки? [да/Нет] ").strip().casefold() in {"да", "д", "yes", "y"}
    except EOFError:
        return False


def _confirm_batch(proposal):
    print(_proposal_text(proposal), file=sys.stderr)
    try:
        return input("Выполнить этот пакет? [да/Нет] ").strip().casefold() in {"да", "д", "yes", "y"}
    except EOFError:
        return False


def _human_summary(result: dict[str, Any]) -> str:
    runtime = result.get("result", result)
    lines = []
    if result.get("question"):
        lines.append(result["question"])
        lines.append("Ответить: /answer " + result["task_id"] + " ВАШ ОТВЕТ")
    elif result.get("phase") == "paused":
        lines.append("Задача приостановлена. Продолжить: /resume " + result["task_id"])
    elif result.get("proposal"):
        lines.append("Ожидает подтверждения." if result["phase"] == "approval_required" else "Пакет отклонён.")
        lines.append(_proposal_text(result["proposal"]))
        lines.append("Для повторного осмотра и согласования используйте /resume " + result["task_id"])
    elif result.get("success"):
        lines.append("Preview ready; no mutation executed." if result.get("phase") == "preview" else "Success: Unreal state read." if result.get("read_only") else
                     "Success: execution and read-back completed." if result.get("phase") == "verify" else "Success: execution completed.")
        if result.get("phase") == "preview":
            lines.append(json.dumps(result.get("document", result.get("plan")), ensure_ascii=False, indent=2))
    else:
        lines.append("Failed during {}.".format(result.get("phase", "execution")))
        error = result.get("error")
        if not error:
            failed = next((c for c in runtime.get("commands", []) if not c.get("success", True)), None)
            if failed:
                error = "{} ({}): {}".format(failed.get("id"), failed.get("action"), failed.get("error"))
            elif runtime.get("errors"):
                error = runtime["errors"][0].get("message")
        if error:
            lines.append(str(error))
        for check in result.get("latest_acceptance", []):
            if not check.get("success") and check.get("error"):
                lines.append(check["error"])
                failed_step = check.get("failed_step")
                if failed_step:
                    expected = failed_step.get("expected", failed_step.get("minimum"))
                    threshold = {"gte": "at least ", "lte": "at most "}.get(failed_step.get("operator"), "")
                    lines.append("Observed {}. Expected {}{}.".format(
                        json.dumps(failed_step.get("actual"), ensure_ascii=False),
                        threshold,
                        json.dumps(expected, ensure_ascii=False)))
        if result.get("execution_succeeded"):
            lines.append("Changes executed, but verification is incomplete or failed.")
    for command in runtime.get("commands", []):
        if not command.get("success") or command.get("skipped"):
            continue
        data = command.get("data", {})
        if result.get("read_only"):
            lines.append(str(command.get("action", "Read result")) + ":\n" + json.dumps(data, ensure_ascii=False, indent=2))
            continue
        path = data.get("asset_path", data.get("path"))
        if path:
            lines.append("{}: {}".format(command["action"], path))
        if "total" in data:
            lines.append("{}: {} found{}".format(command["action"], data["total"], " (output truncated)" if data.get("truncated") else ""))
        actors = data.get("actors", [])
        shown = actors if result.get("success") else actors[:10]
        for actor in shown:
            lines.append("{}: location {}".format(actor.get("label", actor.get("name")), actor.get("location")))
        if len(shown) < len(actors):
            lines.append("… {} more actors; full observations are in the task audit.".format(len(actors) - len(shown)))
    if result.get("task_id"):
        lines.append("Task ID: " + result["task_id"])
    changed = result.get("changed_objects", runtime.get("changed_objects", []))
    if changed:
        lines.append("Changed objects: " + ", ".join(changed))
        if not result.get("success"):
            lines.append("Review these objects before retrying.")
    if result.get("audit_path", runtime.get("audit_path")):
        lines.append("Audit: " + result.get("audit_path", runtime.get("audit_path")))
    if result.get("diagnostics_path"):
        lines.append("Диагностика: " + result["diagnostics_path"])
    for item in result.get("acceptance", []):
        lines.append("{}: {}".format("PASS" if item["success"] else "FAIL", item["description"]))
    return "\n".join(lines)


def _chat(args, agent, verification):
    from .prompt_plan import run_prompt, resume_prompt
    from .task_history import format_tasks, show_task, resolve_task_id
    from .session_control import request_pause
    session = args.session
    mode = "read-only" if args.read_only else args.permissions
    help_text = ("/tasks · /show [ID] · /continue ID · /new · /plan TASK · /permissions [MODE] · "
                 "/resume ID · /answer ID TEXT · /pause ID · /exit")
    print("Harness chat. " + help_text)
    while True:
        try:
            task = input(f"harness [{mode}]> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("Chat closed.")
            return 0
        if not task:
            continue
        if task == "/exit":
            return 0
        if task == "/new":
            session = None
            print("Next prompt starts a new task.")
            continue
        verb, _, value = task.partition(" ")
        value = value.strip()
        try:
            if verb == "/tasks":
                print(format_tasks(list_tasks(args.project), active=session))
                continue
            if verb == "/show":
                print(show_task(args.project, value or session))
                continue
            if session and not task.startswith('/'):
                from .conversation import route
                turn = route(args.project, session, task, mode)
                if turn.intent == 'answer':
                    print(turn.message)
                    continue
            if verb == "/permissions":
                if value:
                    if value not in MODES or ((args.read_only or args.permissions == "read-only") and value != "read-only"):
                        raise ValueError("Invalid mode or read-only chat")
                    mode = value
                print(mode)
                continue
            if verb in {"/continue", "/pause"} and value:
                identifier = resolve_task_id(args.project, value)
                if verb == "/continue":
                    session = identifier
                    print("Context · " + session)
                else:
                    print(request_pause(args.project, identifier)["status"])
                continue
            if task.startswith("/") and (verb not in {"/resume", "/answer", "/plan"} or not value
                                         or (verb == "/answer" and len(value.split(None, 1)) != 2)):
                print(help_text)
                continue
        except (ValueError, OSError, RuntimeError) as exc:
            print(str(exc))
            continue
        project, checks = inspect_project(args.project, allow_runtime_drift=True)
        if any(check["status"] == "fail" for check in checks):
            print(summarize({"success": False, "project": str(project), "checks": checks, "offline": True}))
            continue
        try:
            agent.permissions = "plan" if verb == "/plan" and mode != "read-only" else mode
            if verb in ("/resume", "/answer"):
                parts = task.split(maxsplit=2)
                task_id = resolve_task_id(args.project, parts[1])
                if args.read_only and not load_task(args.project, task_id)["read_only"]:
                    raise ValueError("Read-only chat cannot resume a task that permits mutations")
                result = resume_prompt(agent, task_id, answer=parts[2] if parts[0] == "/answer" and len(parts) == 3 else None)
            else:
                result = run_prompt(agent, value if verb == "/plan" else task, read_only=args.read_only, verify=verification, session=session)
        except KeyboardInterrupt:
            print("Task interrupted. Review its checkpoint and pending request before continuing.")
            return 130
        except (ValueError, OSError, RuntimeError) as exc:
            print("Failed: " + str(exc))
            continue
        print(_human_summary(result))
        if result.get("audit_path"):
            session = result["task_id"]


def delete_actor(transport, selector, confirm):
    """Resolve and show the exact actor before authorizing one standalone deletion."""
    with transport.session():
        observed = transport.submit({'commands': [_command('level.inspect', dict(selector, limit=2), 'target')]})
        if not observed.get('success'):
            return observed
        data = observed['commands'][0]['data']
        if data.get('total') != 1 or len(data.get('actors', [])) != 1:
            return {'success': False, 'phase': 'inspect', 'error': 'Цель не найдена или совпадает с несколькими акторами.'}
        actor = data['actors'][0]
        path = actor['path']
        document = {'commands': [_command('level.delete_actor', {'actor_path': path, 'confirmed': True}, 'delete')]}
        preview = transport.submit(dict(document, dry_run=True))
        if not preview.get('success'):
            return preview
        if not confirm(actor):
            return {'success': False, 'phase': 'cancelled', 'error': 'Удаление отменено.'}
        result = transport.submit(document)
        if not result.get('success'):
            return result
        verification = transport.submit({'commands': [_command('level.inspect', {'actor_path': path, 'limit': 1}, 'check')]})
        verified = verification.get('success') is True and verification['commands'][0]['data'].get('total') == 0
        return {**result, 'success': verified, 'phase': 'verify',
                **({} if verified else {'error': 'Не удалось подтвердить отсутствие актора после удаления.'}),
                'verification': verification}


def _confirm_actor_deletion(actor):
    print(f"Удалить {actor.get('label')} ({actor.get('class')})?\n{actor['path']}")
    try:
        return input("Для удаления введите ДА: ").strip() == 'ДА'
    except EOFError:
        return False


def main(argv: Sequence[str] | None = None, *, transport_factory: Callable[..., Any] = FileExecutionTransport,
         result_callback=None, progress_callback=None, result_formatter=None, auto_save=False) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] == "start":
        from .interactive import launch
        if transport_factory is FileExecutionTransport:
            return launch(arguments[1:])
        return launch(arguments[1:] if arguments else [], cli_main=lambda values, **kwargs: main(values, transport_factory=transport_factory, **kwargs))
    parser = make_parser()
    try:
        args = parser.parse_args(arguments)
        if args.command == 'tool':
            from .wasm_tools import dispatch
            return dispatch(args)
        if args.command == 'experiment':
            from .experiment_workspace import dispatch
            return dispatch(args)
        if args.command in {'ask', 'resume', 'chat'} and args.model_profile is not None:
            from .model_profile import profile as validate_profile
            raw_profile = args.model_profile
            configured = validate_profile(raw_profile)
            explicit = {word.split('=', 1)[0] for word in arguments if word.startswith('--')}
            for key, flag, attribute in [('max_steps', '--max-steps', 'max_steps'),
                                          ('task_timeout', '--task-timeout', 'task_timeout'), ('unreal_timeout', '--timeout', 'timeout')]:
                if key in raw_profile and flag not in explicit:
                    setattr(args, attribute, configured[key])
            if '--max-commands' not in explicit and configured['max_commands_mode'] == 'fixed':
                args.max_commands = configured['max_commands']
            args.model_profile = dict(raw_profile)
            for key, flag, value in [('timeout', '--llm-timeout', args.llm_timeout), ('max_corrections', '--max-corrections', args.max_corrections)]:
                if flag in explicit:
                    args.model_profile[key] = value
        if args.command in {'ask', 'resume', 'chat'} and any(
                arg.split('=', 1)[0] == '--max-steps' for arg in arguments):
            args.model_profile = dict(args.model_profile or {}, progress_step_cap=args.max_steps)
        if args.command == "pause":
            from .session_control import request_pause
            print(json.dumps(request_pause(args.project, args.task_id)))
            return 0
        if args.command == "models":
            models = list_models(endpoint=args.endpoint, api_key=args.api_key, timeout=args.timeout)
            print(json.dumps({"models": models}, ensure_ascii=False) if args.json else "\n".join(models) or "No models listed by server")
            return 0
        if args.command == "doctor":
            report = diagnose(args.project, offline=args.offline, endpoint=args.endpoint, model=args.model,
                              api_key=args.api_key, timeout=args.timeout, transport_factory=transport_factory)
            print(json.dumps(report, ensure_ascii=False) if args.json else summarize(report))
            return 0 if report["success"] else 1
        if args.command == "tasks":
            result = load_task(args.project, args.task_id) if args.task_id else list_tasks(args.project)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "diagnose":
            from .diagnostics import diagnose_task
            print(json.dumps(diagnose_task(args.project, args.task_id), ensure_ascii=False, indent=2))
            return 0
        if args.command == "memory":
            from .memory import ProjectMemory
            from .task_store import import_checkpoints
            memory = ProjectMemory(args.project)
            imported = import_checkpoints(args.project, memory) if args.import_checkpoints else None
            if args.events and not args.task_id:
                raise ValueError("--events requires --task-id")
            result = {"stats": memory.stats(), "context": memory.recall(args.query, task_id=args.task_id, max_chars=6000,
                      field=args.field, event_seq=args.event_seq, archive=args.archive, offset=args.offset,
                      before_seq=args.before_seq, kind=args.kind)}
            if args.events:
                result["events"] = memory.events(args.task_id, args.limit)
            if imported is not None:
                result["import"] = imported
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command in {"ask", "resume", "chat"}:
            if args.system_policy and args.no_project_instructions:
                raise ValueError('--system-policy cannot be combined with --no-project-instructions')
            if getattr(args, "preview", False) and args.permissions != "read-only":
                args.permissions = "plan"
            if args.command == "chat" and (args.single_pass or args.json or args.jsonl):
                raise ValueError("Interactive chat requires the task agent and human-readable output")
            if args.single_pass and args.jsonl:
                raise ValueError("--jsonl requires the task agent")
            if args.command == "resume" and (args.single_pass or args.read_only or args.verify_json):
                raise ValueError("Resume preserves stored settings; --single-pass, --read-only and --verify-json cannot override them")
            if args.command == "ask" and args.single_pass and args.session:
                raise ValueError("--session requires the task agent")
            if args.command == 'ask' and args.session and not args.verify_json:
                from .conversation import route
                turn = route(args.project, args.session, args.task, 'read-only' if args.read_only else args.permissions)
                if turn.intent == 'answer':
                    reply = dict(success=True, phase='conversation', task_id=turn.task_id, message=turn.message)
                    print(json.dumps({'kind': 'task_result', 'report': reply} if args.jsonl else reply,
                                     ensure_ascii=False) if args.jsonl or args.json else turn.message)
                    return 0
            hooks = Hooks.from_file(args.hooks, expected_digest=args.hooks_digest) if args.hooks else (Hooks() if args.no_hooks else None)
            project, checks = inspect_project(args.project, allow_runtime_drift=True)
            if any(check["status"] == "fail" for check in checks):
                report = {"success": False, "phase": "preflight", "project": str(project), "checks": checks, "offline": True}
                if args.jsonl:
                    print(json.dumps({"kind": "task_result", "report": report}, ensure_ascii=False))
                else:
                    print(json.dumps(report, ensure_ascii=False) if args.json else summarize(report))
                return 1
            transport = transport_factory(project, timeout=args.timeout)
            planner = OpenAICompatiblePlanner(endpoint=args.endpoint, model=args.model, api_key=args.api_key, timeout=args.llm_timeout, max_corrections=args.max_corrections, profile=args.model_profile)
            planner.disable_skills = args.no_skills
            if args.observation_tool:
                from .observation_tools import ToolSet
                if args.single_pass:
                    raise ValueError('Observation tools require task mode')
                planner.observation_tools = ToolSet(args.observation_tool)
            verification = json.loads(Path(args.verify_json).read_text(encoding="utf-8-sig")) if args.verify_json else None
            if args.jsonl:
                def progress_callback(event):
                    public = {key: value for key, value in event.items() if key not in {"payload", "response", "raw"}}
                    print(json.dumps(public, ensure_ascii=False), flush=True)
            elif progress_callback is None and not args.json:
                def progress_callback(event):
                    if event["kind"] in {"prompt_plan", "prompt_progress"}:
                        from .interactive import show_progress
                        show_progress(event)
            approve = _confirm_batch if not (args.json or args.jsonl) and sys.stdin.isatty() else None
            if getattr(args, "approve_batch", None) is not None:
                from .permissions import approve_once
                if args.permissions not in {"auto", "review"}:
                    raise ValueError("--approve-batch requires review permissions")
                args.permissions = "review"
                approve = approve_once(load_task(project, args.task_id), args.approve_batch)
            from .project_instructions import load_authority
            authority = load_authority(args.authority_json) if args.authority_json else None
            policy_options = dict(system_policy=args.system_policy, scopes=args.instruction_scope, authority=authority)
            if args.team_json is not None:
                if args.single_pass or not isinstance(args.team_json, list) or not 1 <= len(args.team_json) <= 4:
                    raise ValueError("--team-json requires 1..4 assignments in task mode")
                from .delegation import model_snapshot_reviewer
                def worker():
                    reviewer = OpenAICompatiblePlanner(endpoint=planner.endpoint, model=planner.model,
                        api_key=None if planner.profile.get("oauth_account") else planner.api_key, timeout=planner.timeout, profile=dict(planner.profile))
                    reviewer.ledger = planner.ledger
                    return reviewer
                policy_options.update(review_assignments=args.team_json, snapshot_reviewer=model_snapshot_reviewer(worker))
            from .loop import external_session
            with external_session(args) as external:
                agent = AgentRun(transport, planner, permissions=args.permissions, approve=approve, hooks=hooks,
                                 project_instructions=not args.no_project_instructions, **policy_options) if args.single_pass else TaskAgent(transport, planner, external_tools=external,
                        permissions=args.permissions, approve=approve, project_instructions=not args.no_project_instructions, **policy_options,
                        max_inspection_rounds=(args.model_profile or {}).get('max_inspection_rounds', 6),
                        max_steps=args.max_steps, max_commands=args.max_commands, task_timeout=args.task_timeout,
                        hooks=hooks, progress_callback=progress_callback, auto_save=auto_save,
                        acknowledge_dirty=_confirm_dirty_package if approve is _confirm_batch else None)
                from .prompt_plan import run_prompt, resume_prompt
                if args.command == "chat":
                    return _chat(args, agent, verification)
                if args.command == "resume":
                    result = resume_prompt(agent, args.task_id, answer=args.answer, external_resolution=args.resolve_external)
                elif args.session:
                    result = run_prompt(agent, args.task, read_only=args.read_only, verify=verification, session=args.session)
                else:
                    if args.single_pass:
                        task = args.task
                        for _ in range(5):
                            result = agent.run(task, read_only=args.read_only, verify=verification,
                                               preview=getattr(args, "preview", False), approve=_confirm_high_risk)
                            if result.get("phase") != "clarification" or not result.get("clarification") or not _ask_clarification(result["clarification"]):
                                break
                            task += "\nUser clarification: " + result["clarification"]["answer"]
                    else:
                        result = run_prompt(agent, args.task, read_only=args.read_only, verify=verification)
            if result_callback:
                result_callback(result)
            public_result = redact(result, (getattr(planner, "api_key", None), args.api_key))
            if args.jsonl:
                print(json.dumps({"kind": "task_result", "report": public_result}, ensure_ascii=False), flush=True)
            else:
                print(json.dumps(public_result, ensure_ascii=False, sort_keys=True) if args.json else (result_formatter or _human_summary)(public_result))
            if result.get("phase") in {"approval_required", "clarification", "paused"}:
                return 3
            return 0 if result.get("success") else 1
        project = Path(args.project).expanduser()
        if project.suffix.lower() == ".uproject":
            project = project.parent
        transport = transport_factory(project, timeout=args.timeout)
        if args.command == 'delete-actor':
            selector = {'actor_path': args.actor_path} if args.actor_path else {'actor_label': args.actor_label}
            result = delete_actor(transport, selector, _confirm_actor_deletion)
        else:
            document = build_document(args)
            if args.command == 'set-property':
                from .requirements import guard_writes
                read = transport.submit({'commands': [{'id': 'identity', 'action': 'level.inspect',
                                                        'arguments': {'actor_label': args.actor_label}}]})
                guard_writes('set-property', document['commands'], [{'result': read}])
            if args.command == 'run-json':
                from .action_contract import expand_document_recipes
                if any(c.get('action') == 'level.delete_actor' for c in expand_document_recipes(document)[0]['commands']):
                    raise ValueError('Use delete-actor for an explicit target confirmation')
            result = transport.submit(document, timeout=args.timeout)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        print(_human_summary(result), file=sys.stderr)
        return 0 if result.get("success", False) else 1
    except (ValueError, OSError, TypeError, RuntimeError) as exc:
        if 'args' in locals() and getattr(args, "jsonl", False):
            report = {"success": False, "phase": "configuration_or_transport", "error": str(exc)}
            print(json.dumps({"kind": "task_result", "report": redact(report, (args.api_key,))}, ensure_ascii=False))
            return 2
        if 'args' in locals() and getattr(args, "json", False):
            print(json.dumps({"success": False, "phase": "configuration_or_transport",
                              "error": redact(str(exc), (getattr(args, "api_key", None),))}, ensure_ascii=False))
            return 2
        print("error: {}".format(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
