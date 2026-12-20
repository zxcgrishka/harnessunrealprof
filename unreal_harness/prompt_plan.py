"""Sequence independently verified tasks from one user request."""
import copy
from .policy import infer_read_only
from .plan_scope import ungrounded_sources
from .requirement_registry import (extract_requirements, validate_bindings, final_check,
                                   review_complete_request, record_stage, requirement_sources)


def stage_read_only(plan):
    """A stage can narrow the original request's permissions, never expand them."""
    item = next(item for item in plan["items"] if item["status"] != "verified")
    # Older checkpoints only stored the parent policy. A generated title is not
    # a new user request and may contain prohibitions scoped to other assets.
    return plan["read_only"] or item.get("access", "write") != "write"


def begin(agent, task, read_only, verify):
    requirements = extract_requirements(task)
    stages = agent._plan("plan_tasks", task, {
        "read_only": read_only, "previous_task": agent.previous_task, "phase": "planning",
        "single_outcome": verify is not None or agent.play_only,
        "command_budget_per_stage": agent.max_commands,
        "requirements": requirements,
    })
    if (verify is not None or agent.play_only) and len(stages) != 1:
        raise ValueError("An explicit verification requires one complete outcome")
    items = []
    bound = all(isinstance(s, dict) and 'covers' in s for s in stages)
    if bound:
        validate_bindings(requirements, stages)
    for stage in stages:
        if isinstance(stage, str):  # Third-party planners returning plain titles.
            stage = {"title": stage, "access": "read" if infer_read_only(stage) else "write"}
        if stage["access"] not in ("read", "write"):
            raise ValueError("Invalid stage access")
        items.append({"title": stage["title"], "status": "planned",
                      "covers": stage.get('covers', [r['id'] for r in requirements]),
                      "verification": stage.get('verification', 'inspect'),
                      "spatial": stage.get("spatial") is True and not read_only and stage["access"] == "write",
                      "access": "read" if read_only else stage["access"]})
    agent.prompt_plan = {"task": task, "read_only": read_only, "items": items,
                         "requirements": requirements, "coverage_mode": 'bound' if bound else 'legacy'}


def activate(agent):
    plan = agent.prompt_plan
    if len(plan['items']) > 1 and not plan.get('requirements'):
        from .providers import OpenAICompatiblePlanner
        if isinstance(agent.planner, OpenAICompatiblePlanner):
            from .requirement_registry import migrate_saved_plan
            from .task_store import load_task
            root = getattr(agent.transport, 'project_root', None)
            migrated = migrate_saved_plan(plan, lambda ident: load_task(root, ident))
            plan.update(migrated)
            agent._event({'kind': 'requirement_registry_migration', 'migration': copy.deepcopy(plan['migration'])})
    item = next(item for item in plan["items"] if item["status"] != "verified")
    item.update(status="active", task_id=agent.run_id)
    if len(plan["items"]) > 1:
        agent.planner.prompt_context = {
            "original_request": plan["task"],
            "current_task": item["title"],
            "completed": [step["title"] for step in plan["items"] if step["status"] == "verified"],
            "requirements": requirement_sources(plan, item.get('covers', [])),
            "verification": item.get('verification', 'inspect'),
            "later_play": any(step.get('verification') == 'play'
                              for step in plan['items'][plan['items'].index(item) + 1:]
                              if step['status'] != 'verified'),
        }
        # Saved plans may predate scope validation. Preserve the journal and
        # fixed checks, and distinguish generated restrictions from user intent.
        unsupported = sorted(ungrounded_sources(plan["task"], item["title"]))
        if unsupported:
            agent.planner.prompt_context["ungrounded_source_rules"] = unsupported
            agent._event({"kind": "plan_scope_correction", "rules": unsupported})
    agent._event({"kind": "prompt_plan", "plan": copy.deepcopy(plan)})


def verify_stage(agent, result):
    """Run before completion hooks, while the task budget and trace are still active."""
    plan = agent.prompt_plan
    if not plan or not plan.get('requirements'):
        return
    candidate = copy.deepcopy(plan)
    latest = next((h for h in reversed(agent.history) if h.get('phase') == 'acceptance'), {})
    record_stage(candidate, dict(result, task_id=agent.run_id, history=agent.history,
                                 latest_acceptance=latest.get('checks', [])))
    if not any(item['status'] == 'planned' for item in candidate['items']):
        agent._remaining()
        review = review_complete_request(agent.planner, candidate)
        result['original_request_review'] = review
        failed = [r for r in review.get('requirements', []) if r['status'] != 'verified']
        agent._event({'kind': 'original_request_verification', 'review': review, 'success': not failed})
        if failed:
            raise ValueError('Original request incomplete: ' + '; '.join(
                r['id'] + ' ' + r['reason'] for r in failed))
        final_check(candidate)
        result['requirement_verification'] = copy.deepcopy(candidate['requirements'])
    plan.update(candidate)


def _continue(agent, result):
    while result.get("success") and isinstance(agent.prompt_plan, dict):
        plan = agent.prompt_plan
        pending = next((item for item in plan["items"] if item["status"] == "planned"), None)
        if pending is None:
            break
        result = agent.run(pending["title"], session=result["task_id"], read_only=plan["read_only"])
    return result


def run_prompt(agent, task, *, read_only=False, verify=None, session=None):
    agent.prompt_plan = None
    agent.plan_prompt = callable(getattr(agent.planner, "plan_tasks", None))
    try:
        result = agent.run(task, read_only=read_only, verify=verify, session=session)
        return _continue(agent, result)
    finally:
        agent.plan_prompt = False
        agent.prompt_plan = None


def resume_prompt(agent, task_id, *, answer=None):
    agent.prompt_plan = None
    agent.plan_prompt = True
    original = (agent.permissions, agent.authority, agent.scopes, agent.configured_hooks)
    try:
        result = agent.resume(task_id, answer=answer)
        if agent.prompt_plan:
            agent.permissions = agent.mode
            agent.authority = agent.run_authority
            agent.scopes = agent.run_scopes
            agent.configured_hooks = agent.hooks
        return _continue(agent, result)
    finally:
        agent.permissions, agent.authority, agent.scopes, agent.configured_hooks = original
        agent.plan_prompt = False
        agent.prompt_plan = None
