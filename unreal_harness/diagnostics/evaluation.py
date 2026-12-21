"""Golden checks for prompt-to-Unreal evaluations, independent of model criteria."""
import json
from pathlib import Path
from ..verification.acceptance import validate_criteria, evaluate_criteria
from ..unreal.contracts.action_contract import ACTION_METADATA, validate_document


def render(value, root):
    if isinstance(value, str):
        return value.replace("{root}", root).replace('{label}', root.replace('/', '_').strip('_'))
    if isinstance(value, dict):
        return {key: render(item, root) for key, item in value.items()}
    if isinstance(value, list):
        return [render(item, root) for item in value]
    return value


def load_suite(path):
    suite = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(suite, dict) or suite.get("version") != "1.0" or not isinstance(suite.get("cases"), list) or not suite["cases"]:
        raise ValueError("Evaluation suite requires version 1.0 and non-empty cases")
    ids = set()
    for case in suite["cases"]:
        if not isinstance(case, dict) or not isinstance(case.get("id"), str) or not case["id"].replace("_", "").isalnum() or case["id"] in ids:
            raise ValueError("Case IDs must be unique alphanumeric names with optional underscores")
        ids.add(case["id"])
        tools = case.get('required_tools', [])
        if not isinstance(tools, list) or any(not isinstance(name, str) or name not in ACTION_METADATA for name in tools):
            raise ValueError("required_tools must list registered tools")
        if not isinstance(case.get("task"), str) or not case["task"].strip() or type(case.get("read_only", False)) is not bool:
            raise ValueError("Cases require a task string and a boolean read_only mode")
        if type(case.get('inject_known_failure', False)) is not bool:
            raise ValueError('inject_known_failure must be boolean')
        if case.get("expected", "success") not in ("success", "unsupported"):
            raise ValueError("Case expected must be success or unsupported")
        if type(case.get("reopen", False)) is not bool:
            raise ValueError("Case reopen must be boolean")
        if case.get("reopen") and case.get("expected") == "unsupported":
            raise ValueError("Unsupported cases cannot request reopen checks")
        if case.get("inject_known_failure") and (case.get("read_only") or case.get("expected") == "unsupported"):
            raise ValueError("Failure injection requires a case that permits mutations")
        concrete = render(case, "/Game/HarnessAgentEvals/Validation")
        if concrete.get("setup"):
            validate_document(concrete["setup"])
        if case.get("expected", "success") == "success":
            validate_criteria(concrete.get("criteria"), set(ACTION_METADATA))
    return suite


def quality_metrics(records):
    """Aggregate only observed outcomes. Pending checks are not false successes."""
    def rate(n, d):
        return n / d if d else None

    graded = [r for r in records if 'error' not in r and r.get('reopen', {}).get('status') != 'pending']
    claimed = [r for r in graded if (r.get('agent_result') or {}).get('success') is True]
    false = sum(not r['success'] for r in claimed)
    recovery = [r for r in graded if r['metrics'].get('recovery_attempts', 0)]
    checks = [c for r in graded for c in r.get('checks', [])]
    runs = [r for r in records if r.get('agent_result')]
    tool_cases = [r for r in graded if r.get('required_tools')]
    return {
        'graded': len(graded), 'claimed_successes': len(claimed), 'false_successes': false,
        'false_success_rate': rate(false, len(claimed)),
        'constraint_pass_rate': rate(sum(c['success'] for c in checks), len(checks)),
        'required_tools_rate': rate(sum(not r['missing_tools'] for r in tool_cases), len(tool_cases)),
        'recovery_success_rate': rate(sum(r['success'] for r in recovery), len(recovery)),
        'mean_steps': rate(sum(r['agent_result'].get('steps', 0) for r in runs), len(runs)),
        'mean_elapsed_seconds': rate(sum(r['elapsed_seconds'] for r in records), len(records)),
        'intervention_rate': rate(sum(r['agent_result'].get('phase') in {'approval_required', 'clarification', 'paused'}
                                      for r in runs), len(runs)),
        'estimated_input_tokens': sum(r['agent_result'].get('model_metrics', {}).get('estimated_input_tokens', 0)
                                      for r in runs),
        'context_compactions': sum(r.get('context_compactions', 0) for r in records),
        'hook_failures': sum(r.get('hook_failures', 0) for r in records),
    }


def score(case, agent_result, responses):
    if case.get("expected", "success") == "unsupported":
        return {"success": agent_result.get("success") is False and agent_result.get("phase") == "unsupported" and not agent_result.get("changed_objects"), "checks": []}
    checks = evaluate_criteria(case["criteria"], responses)
    unchanged = not case.get("read_only") or not agent_result.get("changed_objects")
    return {"success": agent_result.get("success") is True and bool(checks) and all(check["success"] for check in checks) and unchanged,
            "checks": checks, "read_only_respected": unchanged}
