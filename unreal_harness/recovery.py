"""Bounded recovery decisions and revisions of retrieval mechanics only."""
import copy

from .action_contract import validate_document
from .guidance import selection_requested


class RecoveryStopped(RuntimeError):
    """Automatic recovery exhausted or explicitly stopped without claiming success."""

    def __init__(self, message, category='recovery_stopped'):
        super().__init__(message)
        self.category = category


TERMINAL_FAILURES = frozenset({'context_limit', 'output_length', 'timeout', 'cancelled',
                               'permissions', 'refusal', 'unknown_execution'})


def failure(kind, error, **details):
    return {"category": kind, "error": str(error)[:1800], **details,
            "rule": "Preserve the original task, completed mutations and fixed predicates; never replay unknown execution."}


def revise_probe(criteria, overrides, criterion_id, patch, task):
    """Keep every predicate/target; adapt bounded retrieval controls, not success."""
    criterion = next((c for c in criteria if c["id"] == criterion_id), None)
    if criterion is None:
        raise ValueError("Unknown criterion ID")
    if not isinstance(patch, dict) or not patch or set(patch) - {"query", "limit", "offset", "selected_only"}:
        raise ValueError("Probe revision accepts only query, limit, offset, selected_only; targets and predicates are fixed")
    value = criterion.get("value")
    if criterion["operator"] != "contains" or not isinstance(value, dict) or not any(value.get(k) for k in ("label", "name", "path", "class")):
        raise ValueError("Probe revision needs a fixed identity predicate; counts/thresholds cannot be weakened by changing filters")
    if patch.get("selected_only") and not selection_requested(task):
        raise ValueError("Cannot introduce an unrequested selection restriction")
    arguments = copy.deepcopy(overrides.get(criterion_id, criterion["command"]["arguments"]))
    if selection_requested(task) and arguments.get("selected_only") and patch.get("selected_only") is False:
        raise ValueError("Cannot broaden an explicitly selected scope")
    arguments.update(copy.deepcopy(patch))
    command = dict(criterion["command"], arguments=arguments)
    validate_document({"commands": [command]})
    result = copy.deepcopy(overrides)
    result[criterion_id] = arguments
    return result


def effective_criteria(criteria, overrides):
    result = copy.deepcopy(criteria)
    for criterion in result:
        if criterion["id"] in overrides:
            criterion["command"]["arguments"] = copy.deepcopy(overrides[criterion["id"]])
    return result


def restore_probes(criteria, events, task, claimed=None):
    restored = {}
    boundary = max((i + 1 for i, e in enumerate(events) if e.get("kind") == "criteria_superseded"), default=0)
    for event in events[boundary:]:
        if event.get("kind") == "probe_revision":
            restored = revise_probe(criteria, restored, event.get("criterion_id"), event.get("patch"), task)
    if claimed is not None and claimed != restored:
        raise ValueError("Checkpoint probe overrides do not match validated revision history")
    return restored
