from ..unreal.contracts.action_contract import is_mutating, expand_document_recipes
from ..recovery.strategies import failure, effective_criteria, command_failure, diagnosed_repair
from ..policy import authorize
from ..unreal.contracts.identity import command_key, semantic_result
from ..security import signature
from ..verification.goal_checks import goal_probes
from ..verification.requirements import persistence_probes, requests_save, new_blueprint_save_checks
from ..unreal.contracts.identity import completed_mutations
from ..planning import work_plan
from ..verification.requirements import guard_writes
from ..planning.decision_review import review_evidence
from ..recovery.read_progress import partition_read_commands
from ..unreal.spatial.dimensions import dimension_probes
from ..unreal.visual.evidence import visual_evidence
from ..session.loop_state import Next

def execute(agent, task, read_only, turn):
    try:
        document = agent._normalize({"commands": turn.step["commands"]}, turn.available, read_only or turn.phase in {"research", "reconcile"})
        settings = getattr(agent.planner, 'profile', {})
        document = authorize(document, turn.available, read_only=read_only or turn.phase == 'reconcile',
                             max_mutations=settings.get('max_mutations'), max_reads=settings.get('max_reads'))
        if turn.phase in {"research", "reconcile"} and all(c["action"].startswith("system.") for c in document["commands"]):
            raise ValueError("Research must inspect project state, not only system capabilities")
        guard_writes(task, document["commands"], agent.history[agent.attempt_start:])
        signatures = agent._signatures(document["commands"])
        duplicate = next((c for c in document['commands'] if is_mutating(c)
                          and command_key(c) in turn.mutations), None)
        if duplicate:
            raise ValueError("Repeated identical mutation blocked; inspect state and revise the step: "
                             + duplicate['id'] + " (" + duplicate['action'] + ")")
        work_plan.allow_batch(agent.active_plan, document["commands"])
    except ValueError as exc:
        turn.program = None
        if turn.bounded_plan or turn.scene:
            return {'success': False, 'phase': 'preflight', 'error': str(exc)}
        if not hasattr(agent.planner, "recover_step"):
            raise
        agent._recover(turn.context, failure("plan_validation", exc))
        turn.phase = "reconcile"
        return Next.DECIDE
    turn.decision_feedback = None
    if not (signatures or turn.generated or turn.bounded_plan or turn.scene or read_only) and agent.step_count < agent.max_steps:
        recent = agent.history[agent.attempt_start:]
        fresh, repeated = partition_read_commands(document['commands'], recent, phase=turn.phase)
        if repeated:
            keys = {command_key(row) for row in repeated['observations']}
            for row in repeated['observations']:
                row['history_index'] += agent.attempt_start
            if not fresh and (keys <= turn.redirected_reads or repeated['confirmed_repeat']) and hasattr(agent.planner, 'recover_step'):
                agent._recover(turn.context, failure('stagnation', repeated['reason']))
                return Next.DECIDE
            turn.redirected_reads.update(keys)
            facts = review_evidence(effective_criteria(agent.criteria, agent.probe_overrides), recent, turn.catalog)
            turn.decision_feedback = dict(facts or {}, repeated_read=repeated)
            agent._event({'kind': 'decision_review', 'reason': 'repeated_read', 'evidence': turn.decision_feedback})
            if not fresh:
                return Next.DECIDE
            document = dict(document, commands=fresh)
    if signatures:
        turn.redirected_reads.clear()
    # Reserve enough commands for the real submission before starting preflight.
    verification_reserve = 0
    expanded_commands = expand_document_recipes(document)[0]['commands']
    if signatures or agent.changed:
        probes = effective_criteria(agent.criteria, agent.probe_overrides)
        disk_probes = persistence_probes(turn.persistence_task, agent.history, read_only=read_only)
        probes += goal_probes(task) + disk_probes + dimension_probes(task, document['commands'], agent.history)
        verification_reserve = agent._probe_cost(probes) + len((turn.verify or {}).get("commands", []))
        if not turn.scene and not turn.bounded_plan and not agent.play_only:
            verification_reserve += 2 * len(agent._compile_targets(
                task, turn.available, probes, proposed=expanded_commands))
        if requests_save(turn.persistence_task, read_only=read_only):
            verification_reserve += new_blueprint_save_checks(expanded_commands, disk_probes)
            verification_reserve += sum(c['action'] in {'blueprint.create', 'blueprint.widget.create', 'material.create', 'material_instance.create',
                                                       'asset.create', 'asset.duplicate', 'material_instance.set_parameters'}
                                        or c['action'] == 'level.open' and 'template' in c['arguments']
                                        for c in expanded_commands)
            verification_reserve += len({signature({k: c['arguments'].get(k)
                                                    for k in ('color', 'metallic', 'roughness')})
                                         for c in document['commands']
                                         if c['action'] == 'level.create_primitive' and 'color' in c['arguments']})
    expanded_count = len(expanded_commands)
    needs_preflight = bool(turn.bounded_plan or turn.scene or any(
        is_mutating(c) or c['action'] == 'backend.operation' or c['action'].startswith('gameplay.')
        for c in expanded_commands))
    execution_cost = expanded_count * (2 if needs_preflight else 1)
    if turn.authoring:
        agent._extend_command_budget(expanded_commands, execution_cost, verification_reserve)
    if agent.command_count + execution_cost + verification_reserve > agent.max_commands:
        remaining = agent.max_commands - agent.command_count
        turn.budget_reason = (f"Task command budget exhausted ({agent.command_count}/{agent.max_commands} used, "
                         f"{execution_cost} needed for execution including any preflight, "
                         f"{verification_reserve} reserved for verification)")
        # Final verification is for completed edits. Preserve an
        # incomplete graph proposal so the next attempt can reconcile it.
        if turn.program is None and agent.changed and turn.phase == 'action' and not turn.scene and agent.criteria:
            current = (effective_criteria(agent.criteria, agent.probe_overrides) +
                       goal_probes(task) + persistence_probes(turn.persistence_task, agent.history, read_only=read_only) +
                       dimension_probes(task, history=agent.history))
            cost = agent._probe_cost(current)
            if (0 < cost <= remaining and not turn.verify
                    and not any(is_mutating(p['command']) for p in current)):
                turn.final_proof = True
                return Next.DECIDE
        return {'success': False, 'phase': 'budget', 'error': turn.budget_reason}
    # Native execution validates the same document. For observations,
    # a separate dry run adds no facts and consumes the command budget.
    preflight = agent._submit(dict(document, dry_run=True), "preflight") if needs_preflight else None
    if preflight is not None and not preflight.get("success"):
        turn.program = None
        agent.history.append({"phase": "preflight", "document": document, "result": preflight})
        agent._persist()
        if turn.scene:
            return {'success': False, 'phase': 'preflight', 'error': 'Spatial preflight failed', 'result': preflight}
        if turn.bounded_plan and hasattr(agent.planner, "recover_step") and turn.index + 1 < agent.max_steps:
            turn.bounded_plan = None
        if turn.bounded_plan:
            err = '; '.join(c.get('error', '') for c in preflight.get('commands', []) if c.get('error')) or 'Bounded plan preflight failed'
            return {'success': False, 'phase': 'preflight', 'error': err, 'result': preflight}
        turn.phase = 'reconcile'
        turn.context['phase'] = turn.phase
        if agent.step_count < agent.max_steps and hasattr(agent.planner, "recover_step"):
            problem = command_failure('preflight', preflight)
            inspection = agent._recover(turn.context, problem)
            if inspection:
                turn.phase = 'action'
                if turn.authoring:
                    turn.pending_repair = diagnosed_repair(document, preflight, problem, inspection)
        return Next.DECIDE
    result = agent._submit(dict(document, dry_run=False), turn.phase)
    if not result.get('success'):
        turn.program = None
    if turn.authoring:
        agent.progress_guard.confirm(document, result=result)
    turn.mutations = completed_mutations(agent.events)
    if signatures:
        agent.last_observation_digest = None
        agent.repeated_observations = 0
        agent.observation_visits.clear()
    agent.last_execution = result
    agent.history.append({"phase": turn.phase, "document": document, "result": result})
    agent._persist()
    if (turn.bounded_plan and not turn.reviewed_retry and not result.get('success')
            and turn.index + 1 < agent.max_steps and hasattr(agent.planner, 'review_retry')):
        retry = agent._review_placement_failure(document, result, verification_reserve)
        if retry:
            turn.reviewed_retry = True
            turn.bounded_plan = [retry]
            return Next.DECIDE
    if turn.bounded_plan and not result.get('success') and hasattr(agent.planner, 'recover_step') and turn.index + 1 < agent.max_steps:
        turn.bounded_plan = None
    if turn.bounded_plan:
        if not result.get('success') or any(c.get('skipped') for c in result['commands']):
            err = '; '.join(c.get('error', '') for c in result.get('commands', []) if c.get('error')) or 'Bounded plan execution failed'
            return {'success': False, 'phase': 'action', 'error': err, 'result': result}
        turn.bounded_executed = True
    if turn.scene and (not result.get('success') or any(c.get('skipped') for c in result['commands'])):
        return {'success': False, 'phase': 'action', 'error': 'Scene batch incomplete', 'result': result}
    if result.get("success") and signatures:
        turn.edited_since_check = True
        milestone = bool(turn.bounded_plan or (turn.scene and turn.scene.batches and turn.scene.batches[0][2]))
        if turn.scene:
            turn.scene.confirm(agent)
        agent._review_capture(task, result, document["commands"], milestone=milestone)
        visual = visual_evidence(task, agent.events) if turn.scene else None
        if visual and visual['required'] and visual['status'] == 'failed':
            return {'success': False, 'phase': 'visual_verification',
                    'error': visual['reason']}
        agent._credit_progress(result, turn.scene)
    turn.phase = "action" if result.get("success") else "reconcile"
    turn.final_proof = bool(not turn.program and agent.step_count >= agent.max_steps and turn.phase == "action"
                       and (signatures or (turn.edited_since_check and agent.criteria
                            and not any(is_mutating(c['command']) for c in agent.criteria))))
    turn.context["phase"] = turn.phase
    if not result.get("success") and agent.step_count < agent.max_steps and hasattr(agent.planner, "recover_step"):
        problem = command_failure('execution', result)
        inspection = agent._recover(turn.context, problem)
        if inspection:
            turn.phase = "action"
            if turn.authoring:
                turn.pending_repair = diagnosed_repair(document, result, problem, inspection)
    elif all(not is_mutating(c) for c in document["commands"]):
        evidence = {'commands': [command_key(c) for c in document['commands']], 'result': semantic_result(result)}
        digest = signature(evidence)
        agent.observation_visits[digest] = agent.observation_visits.get(digest, 0) + 1
        agent.repeated_observations = agent.observation_visits[digest]
        agent.last_observation_digest = digest
        if (not turn.decision_feedback and agent.repeated_observations >= 2 and agent.step_count < agent.max_steps
                and hasattr(agent.planner, "recover_step")):
            agent._recover(turn.context, failure("stagnation", "Repeated identical read produced no new evidence"))
    return Next.DECIDE
