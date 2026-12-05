"""Executable task criteria fixed before project changes."""
import re
from .action_contract import check, obj, arr, STR, ANY, is_mutating, references, validate_document
from .verification import equivalent

CRITERION_PATH_PATTERN = r"^(([A-Za-z_][A-Za-z0-9_]*|[0-9]+)(\.([A-Za-z_][A-Za-z0-9_]*|[0-9]+))*)?$"

CRITERION_SCHEMA = obj({"id": STR, "description": STR, "command": {"type": "object"},
                        "path": {"type": "string", "pattern": CRITERION_PATH_PATTERN, "maxLength": 200}, "operator": {"enum": ["equals", "contains", "exists", "present", "gte", "lte"]},
                        "value": ANY}, ["id", "description", "command", "path", "operator"])
PREPARATION_SCHEMA = obj({"status": {"enum": ["ready", "unsupported", "inspect", "clarify"]}, "goal": STR,
                          "reason": {"type": "string"}, "criteria": arr(CRITERION_SCHEMA, 0, 20),
                          "inspection": arr(obj({"id": STR, "action": STR, "arguments": {"type": "object"}},
                                                ["id", "action", "arguments"]), 1, 3)},
                         ["status", "goal", "criteria"])


def validate_preparation(preparation):
    check(preparation, PREPARATION_SCHEMA, "preparation", allow_refs=False)
    if preparation["status"] == "clarify" and (preparation["criteria"] or not preparation.get("reason", "").strip()
                                                or len(preparation["reason"]) > 500):
        raise ValueError("Clarification requires one short question and empty criteria")
    if preparation["status"] == "inspect":
        if "inspection" not in preparation or preparation["criteria"]:
            raise ValueError("Inspection must specify one to three commands and no criteria")
        if any(references(preparation["inspection"])):
            raise ValueError("Criteria inspection requires literal arguments")
    elif "inspection" in preparation:
        raise ValueError("Inspection commands require status inspect")


def validate_criteria(criteria, available):
    # Keep an actionable error for direct callers, before the generic schema check.
    for criterion in criteria if isinstance(criteria, list) else []:
        path = criterion.get("path") if isinstance(criterion, dict) else None
        if isinstance(path, str) and (len(path) > 200 or not re.fullmatch(CRITERION_PATH_PATTERN, path)):
            raise ValueError("Criterion path " + repr(path) + " supports only dot-separated fields/numeric indices, e.g. actors or actors.0.label; JSONPath filters and brackets are unsupported. For actor membership use path='actors', operator='contains', value={'label':'ExactLabel'}")
    check(criteria, arr(CRITERION_SCHEMA, 1, 20), "criteria", allow_refs=False)
    seen = set()
    for criterion in criteria:
        if criterion["id"] in seen:
            raise ValueError("Duplicate criterion ID")
        seen.add(criterion["id"])
        command = criterion["command"]
        validate_document({"commands": [command]})
        play_verification = command["action"] == "gameplay.verify_startup"
        if (is_mutating(command) and not play_verification) or command["action"] not in available or command.get("condition"):
            raise ValueError("Acceptance criteria require unconditional available read-only actions or an isolated Play check")
        if play_verification:
            steps = command["arguments"].get("steps", [])
            if steps and not any(step["kind"].startswith("assert_") for step in steps):
                raise ValueError("Play acceptance with runtime steps requires at least one behavior assertion")
        if criterion["operator"] not in {"exists", "present"} and "value" not in criterion:
            raise ValueError("Criterion requires a comparison value")
        if criterion["operator"] in {"gte", "lte"} and (type(criterion["value"]) not in (int, float)):
            raise ValueError("Numeric comparison requires a number")
    return criteria


def evaluate_criteria(criteria, responses):
    checks = []
    for index, criterion in enumerate(criteria):
        response = responses[index] if index < len(responses) else {}
        command = next((c for c in response.get("commands", []) if c.get("id") == criterion["command"]["id"]), {})
        found = response.get("success") is True and command.get("success") is True and not command.get("skipped")
        actual = command.get("data")
        try:
            for part in criterion["path"].split(".") if criterion["path"] else []:
                actual = actual[int(part)] if isinstance(actual, list) else actual[part]
        except (KeyError, IndexError, TypeError, ValueError):
            found, actual = False, None
        operator, expected = criterion["operator"], criterion.get("value")
        passed = found
        if operator == "exists":
            passed = found and actual is not None
        elif operator == 'present':
            passed = found  # A successfully read null property is still present.
        elif operator == "equals":
            passed = found and equivalent(actual, expected)
        elif operator == "contains":
            passed = found and isinstance(actual, list) and any(equivalent(item, expected) for item in actual)
        elif operator in {"gte", "lte"}:
            passed = found and type(actual) in (int, float) and (actual >= expected if operator == "gte" else actual <= expected)
        outcome = {"id": criterion["id"], "description": criterion["description"], "success": bool(passed),
                   "actual": actual, "expected": expected, "operator": operator}
        if criterion["command"]["action"] == "gameplay.verify_startup" and command.get("success") is False:
            outcome["error"] = command.get("error")
            outcome["error_code"] = command.get("error_code")
            failed_step = next((step for step in command.get("data", {}).get("steps", [])
                                if step.get("passed") is False), None)
            if failed_step is not None:
                outcome["failed_step"] = failed_step
        checks.append(outcome)
    return checks
