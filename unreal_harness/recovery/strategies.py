"""Bounded recovery decisions and revisions of retrieval mechanics only."""
import copy

from ..unreal.contracts.action_contract import is_mutating, validate_document
from ..unreal.contracts.identity import command_key, semantic_result
from ..security import signature
from ..unreal.guidance import selection_requested


class RecoveryStopped(RuntimeError):
    """Automatic recovery exhausted or explicitly stopped without claiming success."""

    def __init__(self, message, category='recovery_stopped'):
        super().__init__(message)
        self.category = category


TERMINAL_FAILURES = frozenset({'context_limit', 'output_length', 'timeout', 'cancelled',
                               'permissions', 'refusal', 'unknown_execution'})


def recovery_domain(problem):
    """Attribute a recovery to its original failure, even if a repair reply is malformed."""
    category = problem['category']
    if category in {'verification', 'behavior_check'}:
        return 'verification'
    if category in {'stagnation', 'research_execution', 'criteria_inspection'}:
        return 'discovery'
    if category in {'execution', 'preflight'}:
        commands = problem.get('commands') or []
        if commands and all(c.get('action') and not is_mutating(c) for c in commands):
            return 'discovery'
        return 'execution'
    return 'model'


def failure(kind, error, **details):
    return {"category": kind, "error": str(error)[:1800], **details,
            "rule": "Preserve the original task, completed mutations and fixed predicates; never replay unknown execution."}


def command_failure(phase, result):
    """Keep the editor's failure reason even when dry-run failed before command dispatch."""
    failed = [{k: v for k, v in c.items() if k in {
        'id', 'action', 'success', 'error', 'error_code', 'changed_objects'}}
        for c in result.get('commands', []) if not c.get('success') and not c.get('skipped')]
    errors = [c.get('error') for c in failed] + [e.get('message') for e in result.get('errors', [])
                                                if isinstance(e, dict)] + [result.get('error')]
    cause = next((str(e) for e in errors if e), 'Unreal rejected the batch')
    prefix = 'Preflight rejected before execution' if phase == 'preflight' else 'Known Unreal command failure'
    return failure(phase, prefix + ': ' + cause, commands=failed)


def diagnosed_repair(document, result, problem, inspection):
    """Bind the next decision to a known failure and confirmed read-only evidence."""
    if (problem['category'] not in {'preflight', 'execution'} or result.get('success') is not False
            or inspection.get('phase') != 'recovery_inspect'):
        return None
    observation = inspection.get('result', {})
    probes = inspection.get('document', {}).get('commands', [])
    replies = observation.get('commands', [])
    if (not probes or len(probes) != len(replies) or observation.get('success') is not True
            or observation.get('dry_run') or inspection['document'].get('dry_run')
            or observation.get('changed_objects') or any(
                is_mutating(q) or r.get('success') is not True or r.get('skipped')
                or r.get('id') != q.get('id') or r.get('action') != q.get('action')
                or r.get('changed_objects') for q, r in zip(probes, replies))):
        return None
    failed = {c['id'] for c in problem.get('commands', []) if 'id' in c}
    writes = [c for c in document['commands'] if is_mutating(c)
              and (c['id'] in failed or (problem['category'] == 'preflight' and not failed))]
    if not writes:
        return None
    key = signature([problem['category'], [command_key(c) for c in writes],
                     [command_key(q) for q in probes], semantic_result(observation)])
    return dict(key=key, actions=list(dict.fromkeys(c['action'] for c in writes)),
                failure=problem, inspected_by=[q['action'] for q in probes])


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
