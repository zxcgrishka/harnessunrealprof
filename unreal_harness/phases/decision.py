import copy
from ..verification.acceptance import validate_criteria
from ..unreal.contracts.action_contract import is_mutating
from ..unreal.contracts.compatibility import validate_runtime_commands
from ..unreal.guidance import execution_feedback
from ..providers.errors import PlanningFailure
from ..recovery.strategies import effective_criteria
from ..diagnostics.observability import redact
from ..security import signature
from ..verification.goal_checks import goal_probes
from ..verification.requirements import persistence_probes, requests_save
from ..planning import work_plan
from ..planning.decision_review import allowed_catalog, observed_matches, review_stop
from ..unreal.blueprint.tools import tool_requirements
from ..unreal.blueprint.session import planning_view, play_checkpoint
from ..unreal.blueprint.behavior_ir import lower_behavior
from ..unreal.spatial.dimensions import dimension_probes
from ..session.loop_state import Next

def decide(agent, task, read_only, turn):
    if len(agent.history) - (agent.compaction or {}).get('history_offset', 0) >= 16:
        agent._event({'kind': 'context_compaction', 'reason': 'session_history'})
    turn.index = agent.step_count
    agent._remaining()
    turn.context["phase"] = turn.phase
    if agent.memory:
        if agent.knowledge_scope and agent.instructions_enabled:
            turn.context["project_knowledge"] = agent.memory.knowledge(agent.knowledge_scope)
        turn.context["working_summary"] = agent.memory.handoff(agent.run_id)
        turn.context["memory"] = agent.memory.recall(agent.memory_query, task_id=agent.parent_task_id,
                                               max_chars=1400 if agent.memory_query == task else 2200, exclude_task_id=agent.run_id, **agent.memory_lookup)
    step_context = {**turn.context, "phase": turn.phase, "criteria": copy.deepcopy(agent.criteria),
                    'confirmed_changes': sorted(agent.changed),
                    'archive_references': [{'task_id': agent.run_id, 'memory_event_seq': seq, 'phase': e.get('phase'),
                                            'memory_field': 'result', 'memory_archive': True}
                                           for seq, e in list(enumerate(agent.events))[-30:] if e.get('kind') == 'unreal_response'][-4:],
                    "probe_overrides": copy.deepcopy(agent.probe_overrides),
                    "execution_feedback": execution_feedback(agent.history, agent.last_execution),
                    "history": agent._working_history(turn.decision_feedback), "steps_remaining": agent.max_steps - turn.index,
                    "commands_remaining": agent.max_commands - agent.command_count, "seconds_remaining": round(agent._remaining(), 2)}
    if agent.compaction:
        step_context["compaction"] = copy.deepcopy(agent.compaction)
    step_context['active_plan'] = copy.deepcopy(agent.active_plan)
    if agent.review_assignments is not None and turn.phase == "action":
        from ..subagents import TeamSession
        if agent.team_session is None:
            agent.team_session = TeamSession(agent.review_assignments, agent.snapshot_reviewer)
        step_context['team_enabled'] = True
        step_context['team_roster'] = copy.deepcopy(agent.review_assignments)

    if turn.decision_feedback:
        step_context['decision_feedback'] = turn.decision_feedback
    turn.authoring = turn.phase == 'action' and not (turn.scene or turn.bounded_plan or agent.play_only or read_only or turn.final_proof)
    checkpoint = None
    turn.generated = False
    if agent.criteria and turn.phase == 'action' and (turn.authoring or agent.resuming):
        matches = observed_matches(effective_criteria(agent.criteria, agent.probe_overrides),
                                   agent.history[agent.attempt_start:], working_matches=turn.working_matches)
        step_context['observed_matches'] = matches
    if turn.authoring:
        effective = effective_criteria(agent.criteria, agent.probe_overrides)
        state, dag, view = planning_view(effective, agent.history, agent.attempt_start)
        step_context['project_state'] = view
        if turn.implementation_feedback:
            step_context['implementation_feedback'] = turn.implementation_feedback
        live = allowed_catalog(turn.catalog, agent.active_plan)
        names = {m['name'] for m in live}
        step_context['behavior_enabled'] = {'blueprint.graph.inspect', 'blueprint.graph.connect',
                                            'blueprint.graph.add_node', 'blueprint.compile'} <= names
        if agent.interrupted_graph and step_context['behavior_enabled']:
            turn.program, turn.compile_pending = agent.interrupted_graph
            agent.interrupted_graph = None
            agent._event(dict(kind='behavior_resumed', program=turn.program, compile_pending=turn.compile_pending))
        matches = dag['observed_matches']
        step_context['observed_matches'] = matches
        turn.working_matches.update(matches)
        turn.working_matches.difference_update(row['id'] for row in dag['nodes'] if row['status'] == 'unmet')
        agent.progress_guard.confirm({}, checks=[{'id': cid, 'success': True} for cid in matches])
        # A write invalidates current evidence, but should not restart the
        # implementation sequence. Full verification rebuilds this cursor.
        objective = work_plan.objective(agent.active_plan, agent.criteria, turn.working_matches, dag['ready'])
        if objective:
            checkpoint = play_checkpoint(effective, objective)
            if checkpoint:
                probes = (effective + goal_probes(task) + persistence_probes(turn.persistence_task, agent.history, read_only=False)
                          + dimension_probes(task, history=agent.history))
                reserve = (agent._probe_cost(probes)
                           + len((turn.verify or {}).get('commands', []))
                           + 2 * len(agent._compile_targets(task, turn.available, probes)))
                if agent.command_count + 1 + reserve > agent.max_commands:
                    checkpoint = None
            if checkpoint and (checkpoint['key'], state['edit_epoch']) not in turn.checkpoints:
                step_context['play_checkpoint'] = dict(criterion=checkpoint['id'], end=objective['last_step'])
            else:
                checkpoint = None
            objective['requires_recheck'] = sorted(turn.working_matches.difference(matches))
            view = step_context['active_plan']
            view.pop('play_segments', None)
            for number, item in enumerate(view['items'], 1):
                item['working_on'] = number == objective['number'] and bool(objective['checks'])
            step_context['objective'] = objective
            if objective != turn.last_objective:
                agent._event({'kind': 'milestone_verification', 'objective': objective,
                             'observed_matches': matches, 'history_offset': len(agent.history)})
                turn.last_objective = objective
        # Previous attempts can identify an implementation workflow,
        # but only this attempt's observations count towards checks.
        requirements = tool_requirements(turn.catalog, agent.criteria, objective,
                                         agent.history, agent.active_plan,
                                         agent.authoring_tools)
        if requirements != agent.authoring_tools:
            agent._event(dict(kind='authoring_contracts', requirements=requirements))
        agent.authoring_tools = requirements
        step_context['authoring_tools'] = copy.deepcopy(requirements)
        stalled = agent.progress_guard.feedback()
        repair, turn.pending_repair = turn.pending_repair, None
        if repair:
            step_context['repair'] = repair
            if stalled and agent.progress_guard.claim_repair(repair['key']):
                agent._event(dict(kind='repair_turn', key=repair['key'], actions=repair['actions']))
            else:
                repair = None
        if stalled:
            if not turn.focus_announced:
                agent._event({'kind': 'authoring_focus', **stalled})
                turn.focus_announced = True
            retry_contracts = (turn.decision_feedback or {}).get('missing_contracts')
            if turn.focused_steps >= 2 and not (retry_contracts or repair or turn.program):
                return {'success': False, 'phase': 'stagnation', 'objective': objective,
                        'error': 'No new confirmed edit or check after focused planning. '
                                 'Last objective: ' + (objective or {}).get('title', task)[:200]}
            inspections = [c['action'] for row in reversed(agent.history[agent.attempt_start:])
                           for c in row.get('result', {}).get('commands', [])
                           if c.get('success') and not c.get('skipped') and c.get('action')
                           and not row.get('document', {}).get('dry_run')]
            step_context['authoring_focus'] = dict(stalled, allow_targeted_read=not (turn.focused_steps or repair),
                                                   allow_contract_request=not (turn.focused_steps or turn.contract_switched or repair),
                                                   recent_actions=list(dict.fromkeys(inspections))[:24])
            if turn.program is None:
                turn.focused_steps += 1
        else:
            turn.focus_announced = False
            turn.focused_steps = 0
            turn.contract_switched = False
    if turn.requested_evidence is not None:
        step_context['requested_evidence'] = turn.requested_evidence
        turn.requested_evidence = None
    # A behavior proposal spends a planner step. Its reconciliation
    # spends commands and time even after the planner budget is used.
    continuing_graph = turn.program is not None and turn.authoring
    if not (continuing_graph or turn.final_proof):
        if turn.index >= agent.max_steps:
            return Next.EXHAUSTED
        agent.step_count = turn.index + 1
    if continuing_graph:
        turn.step = dict(status='behavior', program=turn.program, commands=[], reason='Reconcile compiled graph')
    elif turn.scene and not turn.final_proof:
        turn.step = turn.scene.next_step(agent)
    elif turn.final_proof:
        turn.step = {'status': 'finish', 'commands': [], 'reason': turn.budget_reason + '. Run reserved host verification.'}
        agent._event({'kind': 'reserved_verification', 'commands_remaining': agent.max_commands - agent.command_count})
    elif agent.play_only:
        turn.step = {'status': 'finish', 'commands': [], 'reason': 'Run isolated Play verification'}
    elif turn.bounded_plan:
        turn.step = ({'status': 'finish', 'commands': [], 'reason': 'Verify bounded plan'}
                if turn.bounded_executed else {'status': 'act', 'commands': turn.bounded_plan, 'reason': 'Execute bounded plan'})
    else:
        if agent.pending_proposal:
            step_context["pending_proposal"] = agent.pending_proposal
            agent.pending_proposal = None
        try:
            turn.step = agent._next_step(task, step_context)
        except PlanningFailure as exc:
            if not step_context.get('authoring_focus') or exc.category != 'schema_validation':
                raise
            return dict(success=False, phase=exc.category, error=str(exc), objective=objective)
    turn.context.update({key: step_context[key] for key in ("recovery", "tool_help") if key in step_context})
    if turn.authoring and isinstance(turn.step, dict) and turn.step.get('status') in {'behavior', 'checkpoint'}:
        if turn.step.get('commands') != []:
            raise ValueError('Host-managed steps cannot include executable commands')
        if turn.step['status'] == 'checkpoint':
            if not checkpoint:
                raise ValueError('No untested Play segment available')
            agent.progress_guard.observe({'status': 'finish'})
            turn.checkpoints.add((checkpoint['key'], state['edit_epoch']))
            result = agent._submit(dict(commands=[checkpoint['command']]), 'incremental_verification')
            agent.history.append(dict(phase='incremental_verification',
                                     document=dict(commands=[checkpoint['command']]), result=result))
            segments = work_plan.record_play(agent.active_plan, [checkpoint], [result], len(agent.events))
            agent.progress_guard.confirm_segments(segments)
            turn.implementation_feedback = dict(kind='play_checkpoint', criterion=checkpoint['id'],
                                           end=objective['last_step'], success=result['success'],
                                           accepted=False, confirmed_segments=segments)
            agent._event(turn.implementation_feedback)
            agent._persist()
            return Next.DECIDE
        if not step_context['behavior_enabled']:
            raise ValueError('Graph editing is unavailable in this phase')
        if not continuing_graph:
            agent._event({"kind": "agent_step", "index": turn.index, "step": turn.step})
        try:
            if turn.program is None:
                agent.progress_guard.observe({'status': 'act'})
                turn.program = lower_behavior(copy.deepcopy(turn.step['program']))
                turn.last_batch = None
                turn.compile_pending = False
                agent._event(dict(kind='behavior_proposal', program=turn.program, reason=turn.step.get('reason')))
            commands = agent._graph_batch(turn.program, state, agent.history, live,
                                   getattr(agent.planner, 'profile', {}).get('max_mutations', 12))
            if not commands and turn.compile_pending:
                from ..verification.requirements import forbids_save
                save = requests_save(turn.persistence_task, read_only=False) and not forbids_save(
                    agent.prompt_plan['task'] if agent.prompt_plan else task)
                commands = [dict(id='behavior_compile', action='blueprint.compile',
                                 arguments=dict(blueprint=turn.program['blueprint'], save=save))]
                turn.compile_pending = False
            elif not commands:
                turn.implementation_feedback = dict(kind='graph_readback', matched=True, accepted=False,
                                               blueprint=turn.program['blueprint'], desired_hash=signature(turn.program))
                agent._event(turn.implementation_feedback)
                turn.program = None
                return Next.DECIDE
            elif any(is_mutating(c) for c in commands):
                turn.compile_pending = True
            if signature(commands) == turn.last_batch:
                raise ValueError('Graph readback did not confirm the requested difference')
            turn.last_batch = signature(commands)
            turn.generated = True
            turn.step = dict(status='act', commands=commands, reason='Apply or inspect graph difference')
        except ValueError as exc:
            turn.implementation_feedback = dict(kind='behavior_rejected', error=str(exc)[:600])
            agent._event(turn.implementation_feedback)
            turn.program = None
            return Next.DECIDE
    if not isinstance(turn.step, dict) or turn.step.get("status") not in {"act", "finish", "unsupported", "recall", "help", "clarify", "update_plan", "team", "external"} or not isinstance(turn.step.get("commands"), list):
        raise ValueError("Invalid next-step response")
    if turn.authoring and not turn.generated:
        agent.progress_guard.observe({'status': turn.step['status']})
    if turn.generated:
        agent._event(dict(kind='graph_execution_step', model_steps=agent.step_count, step=turn.step))
    else:
        agent._event({"kind": "agent_step", "index": turn.index, "step": turn.step})
    focus = step_context.get('authoring_focus')
    if focus and (turn.decision_feedback or {}).get('missing_contracts'):
        # A switch grants exactly one delivery, including on invalid
        # steps from custom planners. Never renew a focused turn here.
        turn.decision_feedback = None
    if focus and turn.step['status'] == 'help' and focus['allow_contract_request'] and not turn.step['commands']:
        # One exact contract switch. No topic search, execution, or
        # replenishment of the ordinary discovery budget.
        name = str(turn.step.get('help_query', '')).strip()
        visible = getattr(agent.planner, 'last_step_contracts', ()) or ()
        if name not in visible and any(m['name'] == name for m in allowed_catalog(turn.catalog, agent.active_plan)):
            turn.decision_feedback = dict(missing_contracts=[name], requested_by='focused_step')
            turn.contract_switched = True
            turn.focused_steps -= 1
            agent._event(dict(kind='contract_request', action=name))
            return Next.DECIDE
    if focus and not turn.generated and (turn.step['status'] not in {'act', 'finish', 'unsupported', 'clarify'} or (
            turn.step['status'] == 'act' and not any(is_mutating(c) for c in turn.step['commands'])
            and (not focus['allow_targeted_read'] or len(turn.step['commands']) != 1))):
        agent._event({'kind': 'authoring_redirect', 'status': turn.step['status']})
        return Next.DECIDE
    if turn.step["status"] != "act" and turn.step["commands"]:
        raise ValueError("Only act steps may contain commands")
    if turn.step['status'] == 'act':
        # The explicit batch was delivered. Do not pin a read-only
        # selection forever after the planner has used it.
        turn.context.pop('tool_help', None)
    if turn.step["status"] in {"help", "recall"}:
        agent.step_count -= 1
    if turn.step["status"] == "external":
        agent.runtime.tools.external_call(agent, turn.step, turn.phase)
        return Next.DECIDE
    if turn.step["status"] == "team":
        if turn.phase != "action" or agent.team_session is None:
            raise ValueError("Team operations are unavailable")
        snapshot = redact({'criteria': agent.criteria, 'plan': agent.active_plan,
                           'latest_observation': agent.last_execution},
                          (getattr(agent.planner, 'api_key', None),))
        operation = turn.step['operation']
        result = agent.team_session.dispatch(operation, worker_id=turn.step['worker_id'] if operation != 'merge' else None,
                                            task=task, snapshot=snapshot, message=turn.step['message'], timeout=min(30, agent._remaining()))
        turn.context['team_result'] = {'operation': operation, 'result': copy.deepcopy(result)}
        agent.history.append({'phase': 'team', 'operation': operation, 'result': result})
        agent._event({'kind': 'team_operation', 'operation': operation, 'result': result})
        return Next.DECIDE
    if turn.step["status"] == "update_plan":
        if turn.phase != "action":
            raise ValueError("Inspect before revising the plan")
        additions = turn.step.get("additional_criteria", [])
        if any(is_mutating(c["command"]) for c in additions):
            raise ValueError("New criteria require read-only probes")
        combined = validate_criteria(agent.criteria + additions, turn.available)
        validate_runtime_commands([c["command"] for c in additions], agent.runtime_schemas)
        agent.active_plan = work_plan.publish(combined, turn.write_actions, agent.active_plan,
            reason=turn.step["reason"], milestones=turn.step["milestones"])
        agent.criteria = copy.deepcopy(combined)
        agent._event({"kind": "plan_published", "plan": agent.active_plan, "additional_criteria": additions})
        return Next.DECIDE
    if turn.step["status"] == "clarify":
        return agent._clarification(turn.step)
    if turn.step["status"] == "unsupported":
        if turn.authoring:
            visible = getattr(agent.planner, 'last_step_contracts', None)
            facts = review_stop(turn.step.get('reason', ''), effective_criteria(agent.criteria, agent.probe_overrides),
                                agent.history[agent.attempt_start:], turn.catalog, agent.active_plan, visible,
                                requirements['required'])
            key = signature([requirements['objective_key'], facts.get('missing_contracts', []),
                             facts.get('unmet_in_observations', [])])
            agent._event(dict(kind='capability_review', visible=sorted(visible or []),
                             missing=facts.get('missing_contracts', [])))
            if ((facts.get('missing_contracts') or (not focus and facts.get('related_actions')))
                    and agent.step_count < agent.max_steps and len(turn.reviewed_stops) < 2
                    and key not in turn.reviewed_stops):
                turn.reviewed_stops.add(key)
                turn.context.pop('tool_help', None)
                turn.decision_feedback = dict(facts, proposed_stop=turn.step.get('reason', '')[:500])
                agent._event({'kind': 'decision_review', 'reason': 'unsupported', 'evidence': facts})
                return Next.DECIDE
        from ..planning.goal_execution import strategy
        decision = strategy(agent, 'execution', turn.step.get('reason', ''), available=turn.available)
        if decision == 'alternative':
            turn.decision_feedback = {'proposed_stop': turn.step.get('reason', '')[:500]}
            return Next.DECIDE
        if decision != 'verify':
            return {"success": False, "phase": "unsupported", "error": turn.step.get("reason", "Task is unsupported")}
        turn.step = dict(status='finish', commands=[], reason='Run independent fixed verification')
    if turn.step["status"] == "help":
        agent._provide_help(turn.step, turn.context, turn.catalog, turn.phase)
        return Next.DECIDE
    if turn.step["status"] == "recall":
        agent._charge_discovery()
        query = turn.step.get("memory_query")
        if agent.memory is None or not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise ValueError("Memory recall requires a project and a query of 1-500 characters")
        lookup = {key: turn.step[source] for source, key in (("memory_field", "field"), ("memory_event_seq", "event_seq"),
                  ("memory_archive", "archive"), ("memory_offset", "offset"),
                  ("memory_before_seq", "before_seq"), ("memory_kind", "kind")) if source in turn.step}
        recalled = agent.memory.recall(query, task_id=agent.parent_task_id, max_chars=2200, exclude_task_id=agent.run_id, **lookup)
        agent.memory_query = query
        agent.memory_lookup = lookup
        turn.context["memory"] = recalled
        turn.requested_evidence = recalled
        agent.history.append({"phase": "memory", "query": query, "result": recalled})
        agent._event({"kind": "memory_recall", "query": query, "result": recalled})
        return Next.DECIDE
    return Next.VERIFY if turn.step['status'] == 'finish' else Next.EXECUTE
