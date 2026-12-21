"""Typed step intents and conservative adaptation of local-model replies."""
import copy
import json
import re
import math

from .action_contract import check, validate_document, is_mutating
from .guidance import selection_requested
from .acceptance import validate_criteria, CRITERION_SCHEMA
from .comparisons import validate_comparison_type, comparison_conflicts


MEMORY_FIELDS = {
    "memory_query": {"type": "string", "minLength": 1, "maxLength": 500},
    "memory_field": {"type": "string", "maxLength": 200},
    "memory_event_seq": {"type": "integer", "minimum": 0},
    "memory_archive": {"type": "boolean"}, "memory_offset": {"type": "integer", "minimum": 0},
    "memory_before_seq": {"type": "integer", "minimum": 0}, "memory_kind": {"type": "string", "maxLength": 100},
}


def parse_content(content):
    """Read only an explicit final JSON answer, never an example in reasoning."""
    if isinstance(content, list):
        content = "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    if isinstance(content, dict):
        return copy.deepcopy(content)
    if not isinstance(content, str):
        raise ValueError("Expected JSON content")
    text = content.strip()
    # Some Qwen-derived templates prefill the opening tag outside content.
    # Only an explicit unique closing boundary can establish the final channel.
    if "</think>" in text and not text.startswith(("<think>", "{", "[", '"', "```")):
        if text.count("</think>") != 1:
            raise ValueError("Ambiguous reasoning boundaries")
        text = text.split("</think>", 1)[1].strip()
    for opening, closing in (("<think>", "</think>"), ("<analysis>", "</analysis>"),
                             ("<|channel>thought", "<channel|>"), ("<|channel|>analysis", "<|channel|>final")):
        if text.startswith(opening):
            if closing not in text:
                raise ValueError("Unclosed reasoning channel; no final answer")
            text = text.split(closing, 1)[1].strip()
    for marker in ("<|channel>final", "<|channel|>final"):
        if text.startswith(marker):
            text = text[len(marker):].strip()
    fence = re.fullmatch(r"```(?:json)?\s*\n?(.*?)\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("Final answer must be a JSON object")
    return value


def normalize_numeric_criteria(preparation, record=None):
    if not isinstance(preparation, dict) or not isinstance(preparation.get("criteria"), list):
        return
    for criterion in preparation["criteria"]:
        if not isinstance(criterion, dict) or not isinstance(criterion.get("operator"), str) or criterion["operator"] not in {"gte", "lte"}:
            continue
        value = criterion.get("value")
        if not isinstance(value, dict) or set(value) != {"type", "value"} or not isinstance(value["type"], str):
            continue
        literal = value["value"]
        integer = value["type"] in {"integer", "int"} and type(literal) is int
        number = value["type"] in {"number", "float", "double"} and type(literal) in (int, float)
        try:
            finite = (integer or number) and math.isfinite(literal)
        except OverflowError:
            finite = False
        if finite:
            criterion["value"] = literal
            if record:
                record({"kind": "model_normalization", "criterion_id": criterion.get("id"), "numeric_literal": value, "normalized_value": literal})


def observed_actor_classes(observations):
    actor_classes = set()
    def collect(value):
        if isinstance(value, dict):
            if isinstance(value.get('class'), str) and 'label' in value and ('location' in value or 'path' in value):
                actor_classes.add(value['class'])
            for child in value.values():
                collect(child)
        elif isinstance(value, list):
            for child in value:
                collect(child)
    collect(observations)
    return actor_classes


def criteria_errors(criteria, available, task, observations=(), known_classes=(), result_schemas=None):
    issues, seen = [], set()
    actor_classes = observed_actor_classes(observations) | set(known_classes)
    for criterion in criteria:
        try:
            validate_criteria([criterion], available, reference_ids={c.get('id') for c in criteria if isinstance(c, dict) and isinstance(c.get('id'), str)})
            identifier = criterion["id"]
            if identifier in seen:
                raise ValueError("Duplicate criterion ID")
            seen.add(identifier)
            if criterion["command"]["action"] == "level.inspect":
                if re.match(r'^actors\.[0-9]+(?:\.|$)', criterion['path']):
                    raise ValueError("Actor array order does not bind a target. Use path='actors', operator='contains', value={'label':'ExactLabel', ...requested properties...} so identity and state match the SAME actor.")
                if criterion['path'] == 'actors' and criterion['operator'] == 'contains' and isinstance(criterion.get('value'), dict):
                    value = criterion['value']
                    if set(value) & {'location', 'rotation', 'scale', 'static_mesh', 'primitive', 'material', 'materials', 'bounds', 'hidden', 'editor_hidden', 'tags'} and not any(isinstance(value.get(k), str) and value[k] for k in ('label', 'name', 'path')):
                        raise ValueError('Actor state check requires label, name or path in the same contains predicate; a transform alone can match an unrelated actor.')
                if criterion["command"]["arguments"].get("selected_only") and not selection_requested(task):
                    raise ValueError("selected_only=true narrows the task to editor selection without user request. Use false or omit selected_only for the whole level")
                if criterion["operator"] == "contains" and isinstance(criterion.get("value"), dict) and set(criterion["value"]) == {"contains"}:
                    raise ValueError("contains compares ONE list item, not a nested contains expression. Use value={'label':'ExactLabel'} on path='actors'; use a separate criterion for every required actor")
            validate_comparison_type(criterion, result_schemas)
            if criterion['command']['action'] == 'level.inspect' and actor_classes:
                expected = criterion.get('value')
                expected_class = expected.get('class') if isinstance(expected, dict) else expected if criterion['path'].endswith('.class') else None
                if criterion['operator'] not in {'equals', 'contains'}:
                    expected_class = None
                for class_path in (expected_class, criterion['command']['arguments'].get('class')):
                    if isinstance(class_path, str) and class_path not in actor_classes and class_path not in task:
                        raise ValueError('Unobserved actor class ' + class_path + '; do not freeze a guessed implementation class. Discover class identity before defining this check, or use inspected actor classes: ' + ', '.join(sorted(actor_classes)[:12]))
        except (ValueError, OverflowError) as exc:
            issues.append({"id": criterion.get("id") if isinstance(criterion, dict) else None, "error": str(exc)[:600]})
    from .fast_path import coverage_errors
    if not issues:
        issues.extend(comparison_conflicts(criteria))
    issues.extend({'id': 'coverage', 'error': error} for error in coverage_errors(task, criteria, observations))
    return issues[:8]


def step_schema(command, memory=False, team=False, *, discovery=True, behavior=None, checkpoint=False, external=None):
    variants = []
    for status in ("act", "finish", "unsupported", "help", "clarify", "update_plan",
                   *(("external",) if external else ()),
                   *(("behavior",) if behavior else ()), *(("checkpoint",) if checkpoint else ()),
                   *(("recall",) if memory else ()), *(("team",) if team else ())):
        if not discovery and status in {'help', 'recall'}:
            continue
        properties = {"status": {"const": status}, "reason": {"type": "string"},
                      "commands": {"type": "array", "maxItems": 20 if status == "act" else 0,
                                   "items": command if status == "act" else {}}}
        required = ["status", "reason", "commands"]
        if status == "act":
            properties["commands"]["minItems"] = 1
        elif status == 'external':
            properties['tool_name'] = {'type': 'string', 'enum': sorted(external)}
            properties['arguments_json'] = {'type': 'string', 'minLength': 2, 'maxLength': 8192}
            required.extend(['tool_name', 'arguments_json'])
        elif status == 'behavior':
            properties['program'] = behavior
            required.append('program')
        elif status == "update_plan":
            names = {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 100}
            properties["milestones"] = {"type": "array", "minItems": 1, "maxItems": 20, "items": {
                "type": "object", "additionalProperties": False, "required": ["title", "checks", "writes"],
                "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 200},
                               "checks": dict(names, minItems=1), "writes": names}}}
            properties["reason"].update(minLength=1, maxLength=500)
            properties["additional_criteria"] = {"type": "array", "items": CRITERION_SCHEMA, "minItems": 1, "maxItems": 5}
            required.append("milestones")
        elif status == "clarify":
            properties["reason"].update(minLength=1, maxLength=500)
        elif status == "help":
            properties["help_query"] = {"type": "string", "minLength": 1, "maxLength": 200}
            required.append("help_query")
        elif status == "team":
            properties["operation"] = {"type": "string", "enum": ["spawn", "wait", "cancel", "message", "merge"]}
            properties["worker_id"] = {"type": "string", "maxLength": 64}
            properties["message"] = {"type": "string", "maxLength": 500}
            required.extend(["operation", "worker_id", "message"])
        elif status == "recall":
            properties.update(copy.deepcopy(MEMORY_FIELDS))
            required.append("memory_query")
        variants.append({"type": "object", "properties": properties, "required": required, "additionalProperties": False})
    return {"oneOf": variants}


def adapt_step(step, *, phase, criteria, catalog, memory=False, record=None):
    """Never turn help/finish/unsupported payloads into executable actions."""
    if not isinstance(step, dict):
        return step
    status = step.get("status")
    if not isinstance(status, str):
        return step
    if status in {"help", "finish", "unsupported", "recall", "clarify", "team"} and step.get("commands") != []:
        payload = step.get("commands")
        quarantined = payload if isinstance(payload, list) else [payload] if payload is not None else []
        step["commands"] = []
        if record and quarantined:
            record({"kind": "model_normalization", "non_action_payload_quarantined": quarantined, "status": status})
    if status == "help" and not str(step.get("help_query") or "").strip():
        text = str(step.get("reason", "")).casefold()
        match = next((m["name"] for m in catalog if m["name"] in text or m["name"].replace(".", " ") in text), "workflow")
        step["help_query"] = match
        if record:
            record({"kind": "model_normalization", "inferred_help_query": match})
    if status == "recall" and memory and not str(step.get("memory_query") or "").strip():
        step["memory_query"] = str(step.get("reason", ""))[:500]
    if status == "act" and step.get("commands") == [] and phase == "action" and criteria:
        step["status"] = "finish"
        if record:
            record({"kind": "model_normalization", "empty_action": "host_acceptance_requested"})
    return step


def validate_step(step, schema, *, task, phase, available):
    if not isinstance(step, dict):
        raise ValueError("Step must be a JSON object")
    variant = next((v for v in schema["oneOf"] if v["properties"]["status"]["const"] == step.get("status")), None)
    if variant is None:
        raise ValueError("Unknown or unavailable step status")
    if step.get("status") == "act" and step.get("commands") == []:
        raise ValueError("An action step must not be empty")
    check(step, variant, "step", allow_refs=False)
    if step['status'] == 'external':
        import json
        if phase != 'action' or not isinstance(json.loads(step['arguments_json']), dict):
            raise ValueError('External calls require an action phase and a JSON object')
    if step["status"] == "team" and phase != "action":
        raise ValueError("Team operations require action phase")
    if step["status"] == "update_plan" and phase != "action":
        raise ValueError("Only revise milestones during the action phase after inspection")
    if step["status"] == "clarify" and not step["reason"].strip():
        raise ValueError("Clarification requires a question")
    if step["status"] == "help" and not step["help_query"].strip():
        raise ValueError("help requires help_query")
    if step["status"] == "recall" and not step["memory_query"].strip():
        raise ValueError("recall requires memory_query")
    if step["status"] != "act":
        return step
    validate_document({"commands": step["commands"]})
    for command in step["commands"]:
        if command["action"] not in available:
            raise ValueError("Unavailable action: " + command["action"])
        if phase in {"research", "reconcile"} and is_mutating(command):
            raise ValueError("This phase permits only read-only commands")
        if command["action"] == "level.inspect" and command["arguments"].get("selected_only") and not selection_requested(task):
            raise ValueError("selected_only=true is only allowed when the user requests editor selection")
    return step
