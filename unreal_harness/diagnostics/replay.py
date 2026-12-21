"""Local incident bundles and replay of recorded model replies without inference."""
import hashlib
import json
from pathlib import Path

from ..unreal.contracts.action_contract import describe_contract, check
from ..verification.acceptance import validate_criteria, PREPARATION_SCHEMA
from ..unreal.protocol import adapt_step, validate_step, step_schema, parse_content, normalize_numeric_criteria, criteria_errors
from .observability import redact
from ..providers.response import final_object
from ..policy import authorize
from ..verification.predicates import normalize_projections


def replay_case(case):
    """No transport, model, shell, or Unreal is reachable from this function."""
    from ..unreal.planner import command_schema, assign_missing_command_ids
    try:
        value = final_object(case.get('response_envelope') or {'choices': [{'message': {'content': case['content']}, 'finish_reason': 'stop'}]})
        if not isinstance(value, dict):
            raise ValueError("Expected a JSON object")
        catalog = describe_contract(case["actions"])
        if case.get('stage') == 'intent':
            from ..unreal.recipes import Recipe
            if value != {'operation': 'fallback'}:
                Recipe(value, case['task'], set(case['actions']), case.get('read_only', False))
            return {'outcome': 'valid_intent', 'operation': value['operation'], 'native_commands_executed': 0}
        if case.get("stage") == "criteria":
            if isinstance(value.get("criteria"), list):
                assign_missing_command_ids([c["command"] for c in value["criteria"] if isinstance(c, dict) and isinstance(c.get("command"), dict)])
            normalize_numeric_criteria(value)
            normalize_projections(value)
            check(value, PREPARATION_SCHEMA, "preparation", allow_refs=False)
            issues = criteria_errors(value.get("criteria", []), set(case["actions"]), case["task"],
                                     case.get('observations', ()), case.get('observed_actor_classes', ()))
            if issues:
                raise ValueError(json.dumps(issues, ensure_ascii=False))
            validate_criteria(value.get("criteria"), set(case["actions"]))
            return {"outcome": "valid_criteria", "native_commands_executed": 0}
        events = []
        assign_missing_command_ids(value.get("commands"))
        adapt_step(value, phase=case.get("phase", "action"), criteria=case.get("criteria", []), catalog=catalog,
                   memory=case.get("memory_available", False), record=events.append)
        names = set(case["actions"])
        if not names:
            raise ValueError("No available actions recorded")
        schema = step_schema(command_schema(names), case.get("memory_available", False))
        validate_step(value, schema, task=case["task"], phase=case.get("phase", "action"), available=names)
        if value['status'] == 'act':
            authorize({'commands': value['commands']}, names, read_only=case.get('read_only', False),
                      reconcile=case.get('phase') in {'research', 'reconcile'})
        return {"outcome": "adapted" if events else "valid_step", "status": value["status"],
                "quarantined_commands": sum(len(e.get("non_action_payload_quarantined", [])) for e in events),
                "native_commands_executed": 0}
    except (ValueError, TypeError, KeyError) as exc:
        return {"outcome": "rejected", "error": str(exc), "native_commands_executed": 0}


def recorded_cases(state):
    cases, payload, last_response = [], None, None
    available = set()
    for event in state["events"]:
        if event.get("kind") == "unreal_response":
            for command in event.get("result", {}).get("commands", []):
                if command.get("action") == "system.capabilities" or command.get("id") == "capabilities":
                    available.update(command.get("data", {}).get("actions", []))
        elif event.get("kind") == "model_request":
            payload = event.get("payload")
        elif event.get("kind") == "model_response":
            last_response = event.get("response")
        elif event.get("kind") in {"model_validation_error", "model_normalization"} and payload and last_response:
            try:
                context = json.loads(payload["messages"][1]["content"])
                content = last_response["choices"][0]["message"]["content"]
                actions = {m["name"] for m in context.get("catalog", [])}
                case = {"task": state["task"], "content": content, "stage": event.get("stage", context.get("stage", "step")),
                        "phase": context.get("phase", "action"), "criteria": context.get("criteria", state["criteria"]),
                        "memory_available": bool(context.get("memory")), "actions": sorted(actions or available),
                        "model": payload.get("model"), "recorded_error": event.get("error"), "source_task_id": state["task_id"]}
                message = last_response['choices'][0]['message']
                case['read_only'] = context.get('read_only', False)
                case['observations'] = context.get('observations', context.get('history', []))
                case['observed_actor_classes'] = context.get('observed_actor_classes', [])
                case['response_envelope'] = {'choices': [{'finish_reason': last_response['choices'][0].get('finish_reason'),
                    'message': {k: message[k] for k in ('content', 'refusal', 'tool_calls', 'reasoning_content') if k in message}}]}
                fingerprint = {k: v for k, v in case.items() if k not in {"source_task_id", "recorded_error"}}
                case["fingerprint"] = hashlib.sha256(json.dumps(fingerprint, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                if not any(c["fingerprint"] == case["fingerprint"] for c in cases):
                    cases.append(case)
            except (ValueError, TypeError, KeyError, IndexError):
                continue
    return cases[-32:]


def write_diagnostic(project, state):
    root = Path(project).resolve()
    if root.suffix.lower() == ".uproject":
        root = root.parent
    if Path(state["project"]).resolve() != root:
        raise ValueError("Diagnostic belongs to another project")
    identifier = state["task_id"]
    if len(identifier) != 32 or any(c not in "0123456789abcdef" for c in identifier):
        raise ValueError("Invalid diagnostic task ID")
    directory = root / "Saved/HarnessDiagnostics"
    if not directory.resolve().is_relative_to(root):
        raise ValueError("Diagnostics directory is outside the project")
    directory.mkdir(parents=True, exist_ok=True)
    cases = recorded_cases(state)
    report = state["report"]
    bundle = {"version": 1, "task_id": identifier, "task": state["task"], "success": report.get("success"),
              "phase": report.get("phase"), "error": report.get("error"),
              "recovery_attempts": report.get("recovery_attempts", 0), "changed_objects": report.get("changed_objects", []),
              "audit_path": report.get("audit_path"), "local_only": True,
              "failures": [e for e in state["events"] if e.get("kind") in {"model_error", "model_validation_error", "policy_rejected", "recovery_started", "recovery_rejected"}
                           or (e.get('kind') == 'unreal_response' and not e.get('result', {}).get('success'))],
              "replay_cases": [{**case, "replay": replay_case(case)} for case in cases],
              "checkpoint": state}
    path = directory / (identifier + ".json")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(redact(bundle), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    return {"path": str(path), "task_id": identifier, "phase": bundle["phase"], "error": bundle["error"],
            "recovery_attempts": bundle["recovery_attempts"], "replay_cases": len(cases), "local_only": True}


def diagnose_task(project, task_id=None):
    from ..session.store import load_task, list_tasks
    if task_id is None:
        task = next((t for t in list_tasks(project) if t.get("status") in {"stopped", "unfinished"}), None)
        if task is None:
            raise ValueError("No stopped tasks found; provide an explicit task ID")
        task_id = task["task_id"]
    return write_diagnostic(project, load_task(project, task_id))
