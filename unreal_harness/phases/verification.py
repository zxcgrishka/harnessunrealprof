import copy
from ..verification.acceptance import evaluate_criteria
from ..unreal.contracts.action_contract import is_mutating
from ..recovery.strategies import failure, effective_criteria
from ..verification.goal_checks import goal_probes, verify_goal
from ..verification.requirements import persistence_probes, persistence_errors, requests_save
from ..unreal.contracts.identity import completed_mutations
from ..planning import work_plan
from ..unreal.spatial.dimensions import dimension_probes, verify_dimensions
from ..unreal.visual.evidence import visual_evidence
from ..unreal.scene.program import readback
from ..session.loop_state import Next

def verify_outcome(agent, task, read_only, turn):
    turn.decision_feedback = None
    if turn.phase in {"research", "reconcile"}:
        from ..recovery.transitions import finish_transition
        transition = finish_transition(agent.history, effective_criteria(agent.criteria, agent.probe_overrides),
                                       agent.attempt_start)
        agent._event(dict(kind='verification_transition', **transition))
        if transition['state'] == 'blocked':
            return dict(success=False, phase='reconcile', error=transition['reason'])
        for probe in transition['reads']:
            refresh = agent._submit(dict(commands=[probe]), 'recovery_inspect')
            agent.history.append(dict(phase='recovery_inspect', document=dict(commands=[probe]), result=refresh))
            if not refresh.get('success'):
                return dict(success=False, phase='reconcile', error='Fixed reconciliation inspection failed', result=refresh)
        turn.phase = turn.context['phase'] = 'action'
    probes = effective_criteria(agent.criteria, agent.probe_overrides)
    disk_checks = persistence_probes(turn.persistence_task, agent.history, read_only=read_only)
    dimension_checks = dimension_probes(task, history=agent.history)
    disk_count = len(disk_checks)
    disk_checks = [*disk_checks, *goal_probes(task), *dimension_checks]
    reserved = {c["id"] for c in probes}
    for probe in disk_checks:
        while probe["id"] in reserved:
            probe["id"] += "_"
        reserved.add(probe["id"])
    probes = [*probes, *disk_checks]
    if not turn.scene and not turn.bounded_plan and not agent.play_only and not agent.recheck_only:
        agent._finalize_blueprints(task, turn.available, probes, turn.verify)
        turn.mutations = completed_mutations(agent.events)
    agent._lifecycle("before_verification", {"probes": probes})
    responses = agent._execute_probes(probes)
    checks = evaluate_criteria(probes, responses)
    if turn.scene:
        try:
            evidence = []
            actors = readback(agent.scene_program, responses, evidence=evidence)
            if agent.scene_program.get('mode') == 'placement':
                description = f'Inspected {len(actors)} placed primitives'
                agent._event({'kind': 'spatial_outcome', 'source': 'level.inspect',
                              'count': len(actors), 'verification': evidence})
            else:
                review = agent._plan('review_spatial_plan', task, {
                    'phase': 'as_built', 'constraints_verified': agent.scene_program['constraints'],
                    'verification': evidence, 'save_requested': requests_save(turn.persistence_task, read_only=read_only),
                    'actors': [{k: a[k] for k in ('label', 'primitive', 'location', 'rotation',
                               'scale', 'color', 'material', 'collision', 'hidden') if k in a} for a in actors]})
                agent._event({'kind': 'spatial_outcome', 'review': review, 'verification': evidence})
                if review['verdict'] != 'matches':
                    raise ValueError(review['reason'])
                description = review['reason']
            checks.append({'id': 'host_spatial', 'success': True, 'description': description})
        except ValueError as exc:
            checks.append(agent._requirement_failure('spatial', str(exc), reserved))
    for check_result in checks[len(agent.criteria):len(agent.criteria) + disk_count]:
        check_result["host_requirement"] = "persistence"
    checks.extend(verify_goal(task, responses, agent.history, program=agent.scene_program))
    checks.extend(verify_dimensions(task, responses[-len(dimension_checks):] if dimension_checks else [], history=agent.history))
    for error in persistence_errors(turn.persistence_task, agent.history, read_only=read_only):
        checks.append(agent._requirement_failure("save", error, reserved))
    visual = visual_evidence(task, agent.events)
    if visual["required"]:
        if visual["status"] != "passed":
            checks.append(agent._requirement_failure("visual", visual["reason"], reserved))
        else:
            checks.append({"id": agent._requirement_id("visual", reserved), "host_requirement": "visual",
                           "description": visual["reason"], "success": True})
    if requests_save(turn.persistence_task, read_only=read_only) and (agent.changed or disk_count or completed_mutations(agent.events)) and all(c['success'] for c in checks):
        from ..verification.reopen import verify_saved_state
        report = verify_saved_state(getattr(agent.transport, 'project_root', None) or '',
            [p for p in probes if not is_mutating(p['command'])], agent._world_evidence + agent.history, timeout=agent._remaining())
        if report['success']:
            if turn.scene:
                try:
                    report['spatial_verification'] = []
                    readback(agent.scene_program, [{'success': True, 'commands': [c]}
                             for c in report['result']['commands']], phase='reopened',
                             evidence=report['spatial_verification'])
                except ValueError as exc:
                    report['checks'].append(agent._requirement_failure('spatial_disk', str(exc), reserved))
            extra = verify_goal(task, [report['result']], agent.history, program=agent.scene_program)
            extra.extend(verify_dimensions(task, [report['result']], history=agent.history))
            report['success'] = all(c['success'] for c in extra + report['checks'])
            report['checks'].extend(extra)
        agent._event({'kind': 'reopen_verification', 'report': report})
        checks.append({'id': agent._requirement_id('reopen', reserved), 'host_requirement': 'persistence',
                       'success': report['success'], 'description': report.get('error', 'Recheck saved state in a fresh Editor')})
    entry = {"phase": "acceptance", "checks": checks, "results": responses,
             'probes': [copy.deepcopy(c['command']) for c in probes]}
    agent.history.append(entry)
    agent.active_plan = work_plan.record_checks(agent.active_plan, checks, len(agent.events))
    segments = work_plan.record_play(agent.active_plan, probes, responses, len(agent.events))
    advanced = False
    if turn.authoring:
        turn.working_matches = {c['id'] for c in checks if c['success'] and not c.get('host_requirement')}
        advanced = agent.progress_guard.confirm_segments(segments)
        agent.progress_guard.confirm({}, checks=checks)
    if not all(c["success"] for c in checks) and all(i["status"] == "verified" for i in agent.active_plan["items"]):
        agent.active_plan["items"][-1]["status"] = "active"
    agent._event({"kind": "plan_progress", "plan": agent.active_plan, "checks": checks})
    agent._event({'kind': 'verification', 'checks': checks})
    agent._lifecycle("after_verification", {"checks": checks})
    agent._persist()
    if turn.final_proof and not agent.recheck_only and not (turn.scene and not turn.scene.batches and not turn.scene.save):
        extra = None
        if turn.verify and all(c['success'] for c in checks):
            extra = agent._submit(dict(turn.verify, dry_run=False), 'explicit_verification')
            agent.history.append({'phase': 'explicit_verification', 'result': extra})
        return {"success": False, "phase": "budget", "acceptance": checks, "reserved_explicit": extra,
                "error": turn.budget_reason + ". Host checks recorded, planner completion still outstanding."}
    if agent.recheck_only and not all(c['success'] for c in checks):
        return dict(success=False, phase='verify', acceptance=checks,
                    error='При повторной проверке обнаружено расхождение с сохранённым результатом.')
    if turn.scene and not all(c['success'] for c in checks):
        return {'success': False, 'phase': 'verify', 'acceptance': checks,
                'error': 'Spatial verification failed: ' + '; '.join(
                    c.get('description', c['id']) for c in checks if not c['success'])}
    if visual["required"] and visual["status"] != "passed":
        if (not agent.recheck_only and visual["status"] == "failed" and turn.index + 1 < agent.max_steps
                and hasattr(agent.planner, "recover_step")):
            turn.bounded_plan = None
            turn.context["visual_correction"] = True
            agent._recover(turn.context, failure("verification", visual["reason"], checks=checks))
            return Next.DECIDE
        return {"success": False, "phase": "visual_verification", "error": visual["reason"],
                "acceptance": checks}
    if all(item["success"] for item in checks):
        extra = None
        if turn.verify is not None:
            extra = agent._submit(turn.verify, "explicit_verification")
            agent.history.append({"phase": "explicit_verification", "result": extra})
            if not extra.get("success") or any(c.get("skipped") or not c.get("success") for c in extra.get("commands", [])):
                if turn.verify["commands"][0]["action"] == "gameplay.verify_startup":
                    return {"success": False, "phase": "explicit_verification",
                            "error": "Explicit Play verification did not pass", "result": extra,
                            "acceptance": checks}
                if agent.recheck_only or not hasattr(agent.planner, "recover_step") or turn.index + 1 >= agent.max_steps:
                    return {"success": False, "phase": "explicit_verification", "result": extra,
                            "error": "Explicit verification did not pass", "acceptance": checks}
                turn.bounded_plan = None
                agent.active_plan["items"][-1]["status"] = "active"
                agent._recover(turn.context, failure("verification", "Explicit verification failed", checks=checks))
                return Next.DECIDE
        result = {"success": True, "phase": "verify", "acceptance": checks, "read_only": read_only,
                  "execution_succeeded": True, "verification": {"success": True, "results": responses}}
        if extra is not None:
            result["verification"]["explicit"] = extra
        if read_only:
            result["result"] = {"success": True, "commands": [c for response in responses for c in response.get("commands", [])]}
        return result
    if turn.bounded_plan and hasattr(agent.planner, "recover_step") and turn.index + 1 < agent.max_steps:
        turn.bounded_plan = None
    if turn.bounded_plan or agent.play_only:
        reason = 'Play verification did not pass' if agent.play_only else 'Plan read-back did not match'
        return {'success': False, 'phase': 'verify', 'error': reason, 'acceptance': checks}
    turn.phase = "action"
    passed = sum(1 for c in checks if c.get('success') and not c.get('host_requirement'))
    improved = advanced or (turn.edited_since_check and passed > turn.best_passed)
    turn.best_passed = max(turn.best_passed, passed)
    turn.edited_since_check = False
    if improved:
        # The next action receives the failed IDs through execution_feedback.
        # Keep recovery attempts for stalled checks and execution failures.
        agent._extend_steps(2, turn.scene, 'verification')
        return Next.DECIDE
    if agent.prompt_plan and callable(getattr(agent.planner, 'review_strategy', None)):
        from ..planning.goal_execution import strategy
        failures = ', '.join(c['id'] for c in checks if not c['success'])
        verdict = strategy(agent, 'verification', 'Failed fixed checks: ' + failures, available=turn.available)
        if verdict == 'alternative':
            turn.decision_feedback = {'failed_checks': failures}
            return Next.DECIDE
        if verdict != 'blocked' or turn.index + 1 >= agent.max_steps:
            return dict(success=False, phase='verify', acceptance=checks,
                        error='Не подтверждены проверки — ' + failures)
    if turn.index + 1 < agent.max_steps and hasattr(agent.planner, "recover_step"):
        agent._recover(turn.context, failure("verification", "Fixed acceptance checks did not pass", checks=checks))
    return Next.DECIDE
