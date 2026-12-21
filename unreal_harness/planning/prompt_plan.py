"""Sequence independently verified tasks from one user request."""
import copy
from . import goal_graph
from ..policy import infer_read_only
from .plan_scope import ungrounded_sources
from .requirement_registry import (extract_requirements, validate_bindings, final_check,
                                   review_complete_request, record_stage, requirement_sources)


from .handoff import current_item, advance_plan


def _recheck_deferred(agent, plan):
    """Run original immutable predicates before final semantic review."""
    from ..verification.acceptance import evaluate_criteria, validate_criteria
    for item in plan['items']:
        manual = item['status'] == 'accepted_by_user'
        if not manual and not item.get('needs_recheck'):
            continue
        probes = validate_criteria(item['deferred_checks' if manual else 'outcome_checks'], agent.available_actions)
        agent._lifecycle('before_verification', {'probes': probes})
        results = agent._execute_probes(probes)
        checks = evaluate_criteria(probes, results)
        entry = dict(phase='deferred_verification', probes=[c['command'] for c in probes], results=results, checks=checks,
                     deferred_task_id=item['task_id'])
        agent.history.append(entry)
        agent.report.setdefault('deferred_acceptance', {})[item['task_id']] = checks
        agent._event(dict(kind='deferred_verification', task_id=item['task_id'], checks=checks))
        agent._lifecycle('after_verification', {'checks': checks})
        failed = [c['id'] for c in checks if not c['success']]
        if failed:
            raise ValueError('Не прошли отложенные проверки ' + ', '.join(failed))
        record_stage(plan, dict(success=True, task_id=item['task_id'], latest_acceptance=checks,
                                history=[dict(entry, phase='acceptance')]))
        item['requirement_evidence']['rechecked_in'] = agent.run_id
        item.pop('needs_recheck', None)
        item['status'] = 'verified'


def stage_read_only(plan):
    """A stage can narrow the original request's permissions, never expand them."""
    if not plan.get('graph_version'):
        goal_graph.initialize(plan)
    item = current_item(plan)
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
                      "relationships": stage.get("relationships") is True,
                      "access": "read" if read_only else stage["access"]})
    agent.prompt_plan = {"task": task, "read_only": read_only, "items": items,
                         "requirements": requirements, "coverage_mode": 'bound' if bound else 'legacy'}
    goal_graph.initialize(agent.prompt_plan, stages)


def activate(agent):
    plan = agent.prompt_plan
    if len(plan['items']) > 1 and not plan.get('requirements'):
        if getattr(agent.planner, 'supports_requirement_migration', False):
            from .requirement_registry import migrate_saved_plan
            from ..session.store import load_task
            root = getattr(agent.transport, 'project_root', None)
            migrated = migrate_saved_plan(plan, lambda ident: load_task(root, ident))
            plan.update(migrated)
            agent._event({'kind': 'requirement_registry_migration', 'migration': copy.deepcopy(plan['migration'])})
    item = current_item(plan)
    item.update(status="active", task_id=agent.run_id)
    if len(plan["items"]) > 1:
        agent.planner.prompt_context = {
            "original_request": plan["task"],
            "current_task": item["title"],
            "completed": [step["title"] for step in plan["items"] if step["status"] == "verified"],
            "accepted_by_user": [step['acknowledgement'] for step in plan['items']
                                 if step['status'] == 'accepted_by_user'],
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
    if candidate.get('graph_version'):
        from ..recovery.strategies import effective_criteria
        item = current_item(candidate)
        item['outcome_checks'] = effective_criteria(agent.criteria, agent.probe_overrides)
        item['written_objects'] = sorted(agent.changed)
    latest = next((h for h in reversed(agent.history) if h.get('phase') == 'acceptance'), {})
    record_stage(candidate, dict(result, task_id=agent.run_id, history=agent.history,
                                 latest_acceptance=latest.get('checks', [])))
    if not any(item['status'] in {'planned', 'blocked'} for item in candidate['items']):
        _recheck_deferred(agent, candidate)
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
    while isinstance(agent.prompt_plan, dict) and (result.get('success') or result.get('continue_independent')):
        plan = agent.prompt_plan
        pending = goal_graph.select(plan)
        if pending is None:
            break
        if pending['status'] != 'planned':
            raise ValueError('A continuation cannot replay an active stage')
        role = ('play' if pending.get('verification') == 'play' else
                'inspect' if pending.get('access') == 'read' else 'author')
        models = getattr(agent.planner, 'profile', {}).get('worker_models') or {}
        if role in models:
            pending['worker'] = dict(role=role, model=models[role])
            from ..subagents import stage_executor
            executor = stage_executor(agent, role, models[role])
        else:
            executor = agent
        result = executor.run(pending["title"], session=result["task_id"], read_only=plan["read_only"])
        agent.prompt_plan = executor.prompt_plan
    return result


def run_prompt(agent, task, *, read_only=False, verify=None, session=None):
    if hasattr(agent.planner, 'ledger'):
        from ..providers.routing import Ledger
        agent.planner.ledger = Ledger()
    if session and not read_only and verify is None and agent.permissions in {'review', 'auto'}:
        from ..session.conversation import route
        turn = route(getattr(agent.transport, 'project_root', None), session, task, agent.permissions)
        if turn.intent == 'answer':
            return dict(success=True, phase='conversation', message=turn.message, task_id=turn.task_id)
        if turn.intent in {'advance', 'resume'}:
            return resume_prompt(agent, turn.task_id, advance=task if turn.intent == 'advance' else None)
    agent.prompt_plan = None
    agent.plan_prompt = callable(getattr(agent.planner, "plan_tasks", None))
    try:
        result = agent.run(task, read_only=read_only, verify=verify, session=session)
        return _continue(agent, result)
    finally:
        agent.plan_prompt = False
        agent.prompt_plan = None


def resume_prompt(agent, task_id, *, answer=None, advance=None, external_resolution=None):
    if hasattr(agent.planner, 'ledger'):
        from ..providers.routing import Ledger
        agent.planner.ledger = Ledger()
    agent.prompt_plan = None
    agent.plan_prompt = True
    original = (agent.permissions, agent.authority, agent.scopes, agent.configured_hooks)
    try:
        options = {'advance': advance} if advance else {}
        if external_resolution is not None:
            options['external_resolution'] = external_resolution
        result = agent.resume(task_id, answer=answer, **options)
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
