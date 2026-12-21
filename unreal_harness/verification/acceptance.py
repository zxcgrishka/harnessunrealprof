"""Executable task criteria fixed before project changes."""
import re
from ..unreal.contracts.action_contract import check, obj, arr, STR, ANY, MAX_COMMANDS, is_mutating, references, validate_document
from .checks import equivalent

CRITERION_PATH_PATTERN = r"^(([A-Za-z_][A-Za-z0-9_]*|[0-9]+)(\.([A-Za-z_][A-Za-z0-9_]*|[0-9]+))*)?$"

CRITERION_SCHEMA = obj({"id": STR, "description": STR, "command": {"type": "object"},
                        "path": {"type": "string", "pattern": CRITERION_PATH_PATTERN, "maxLength": 200}, "operator": {"enum": ["equals", "contains", "exists", "present", "gte", "lte"]},
                        "value": ANY,
                        "compare_to": obj({"criterion_id": STR, "path": {"type": "string", "pattern": CRITERION_PATH_PATTERN, "maxLength": 200}}, ["criterion_id", "path"])}, ["id", "description", "command", "path", "operator"])
GAP_TEXT = {"type": "string", "minLength": 1, "maxLength": 600}
VERIFICATION_GAPS = arr(obj({"requirement": GAP_TEXT, "reason": GAP_TEXT, "missing_capability": GAP_TEXT},
                            ["requirement", "reason", "missing_capability"]), 1, 20)
PREPARATION_SCHEMA = obj({"status": {"enum": ["ready", "unsupported", "inspect", "clarify"]}, "goal": STR,
                          "verification_gaps": VERIFICATION_GAPS,
                          "reason": {"type": "string"}, "criteria": arr(CRITERION_SCHEMA, 0, 20),
                          "inspection": arr(obj({"id": STR, "action": STR, "arguments": {"type": "object"}},
                                                ["id", "action", "arguments"]), 1, MAX_COMMANDS)},
                         ["status", "goal", "criteria"])


def validate_preparation(preparation):
    check(preparation, PREPARATION_SCHEMA, "preparation", allow_refs=False)
    if "verification_gaps" in preparation:
        if preparation["status"] != "ready" or not preparation["criteria"]:
            raise ValueError("Verification gaps require ready status and at least one concrete check")
        if any(not field.strip() for gap in preparation["verification_gaps"] for field in gap.values()):
            raise ValueError("Identify each unchecked requirement, reason and missing capability")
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


def validate_criteria(criteria, available, *, reference_ids=None, max_criteria=20):
    # Keep an actionable error for direct callers, before the generic schema check.
    for criterion in criteria if isinstance(criteria, list) else []:
        path = criterion.get("path") if isinstance(criterion, dict) else None
        if isinstance(path, str) and (len(path) > 200 or not re.fullmatch(CRITERION_PATH_PATTERN, path)):
            raise ValueError("Criterion path " + repr(path) + " supports only dot-separated fields/numeric indices, e.g. actors or actors.0.label; JSONPath filters and brackets are unsupported. For actor membership use path='actors', operator='contains', value={'label':'ExactLabel'}")
    check(criteria, arr(CRITERION_SCHEMA, 1, max_criteria), "criteria", allow_refs=False)
    seen = set()
    identifiers = reference_ids if reference_ids is not None else {c['id'] for c in criteria}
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
            if steps and not any(step["kind"].startswith("assert_") or step["kind"] in {"wait_state", "invoke_event"}
                                 for step in steps):
                raise ValueError("Play acceptance with runtime steps requires at least one behavior assertion")
        relation = criterion.get('compare_to')
        if relation:
            if ('value' in criterion or relation['criterion_id'] not in identifiers
                    or relation['criterion_id'] == criterion['id'] or criterion['operator'] in {'exists', 'present'}):
                raise ValueError('Comparison needs another criterion ID, a value operator and no literal value')
        if criterion["operator"] not in {"exists", "present"} and "value" not in criterion and not relation:
            raise ValueError("Criterion requires a comparison value")
        if criterion["operator"] in {"gte", "lte"} and not relation and (type(criterion["value"]) not in (int, float)):
            raise ValueError("Numeric comparison requires a number")
    return criteria


def _asset_object_path(path):
    if isinstance(path, str) and path.startswith("/") and "." not in path and ":" not in path:
        name = path.rsplit("/", 1)[-1]
        if name:
            return path + "." + name
    return path


def evaluate_criteria(criteria, responses):
    checks = []
    indexed = {c['id']: (c, responses[i] if i < len(responses) else {}) for i, c in enumerate(criteria)}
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
        if criterion.get('compare_to'):
            reference = criterion['compare_to']
            other, reply = indexed.get(reference['criterion_id'], ({}, {}))
            item = next((c for c in reply.get('commands', []) if c.get('id') == other.get('command', {}).get('id')), {})
            valid = reply.get('success') is True and item.get('success') is True and not item.get('skipped')
            expected = item.get('data')
            try:
                for part in reference['path'].split('.') if reference['path'] else []:
                    expected = expected[int(part)] if isinstance(expected, list) else expected[part]
            except (KeyError, IndexError, TypeError, ValueError):
                valid, expected = False, None
            found = found and valid
        passed = found
        if operator == "exists":
            passed = found and actual is not None
        elif operator == 'present':
            passed = found  # A successfully read null property is still present.
        elif operator == "equals":
            comparable = expected
            if criterion["command"]["action"] == "asset.inspect":
                if criterion["path"] == "path":
                    comparable = _asset_object_path(expected)
                elif not criterion["path"] and isinstance(expected, dict) and "path" in expected:
                    comparable = {**expected, "path": _asset_object_path(expected["path"])}
            passed = found and (equivalent(actual, expected) or equivalent(actual, comparable))
        elif operator == "contains":
            passed = found and isinstance(actual, list) and any(equivalent(item, expected) for item in actual)
            if (not passed and found and criterion['command']['action'] == 'blueprint.graph.inspect'
                    and criterion['path'] == 'connections'):
                from .predicates import contains_graph_connection
                passed = contains_graph_connection(command['data'], expected)
        elif operator in {"gte", "lte"}:
            passed = found and type(actual) in (int, float) and type(expected) in (int, float) and (actual >= expected if operator == "gte" else actual <= expected)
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
