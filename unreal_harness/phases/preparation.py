import copy
from ..verification.acceptance import validate_preparation, validate_criteria
from ..unreal.contracts.compatibility import validate_runtime_commands
from ..session.paths import project_root
from ..providers.errors import PlanningFailure
from ..unreal.protocol import observed_actor_classes
from ..recovery.strategies import failure, effective_criteria
from ..policy import authorize, missing_explicit_capability, requests_play_verification
from ..unreal.contracts.identity import command_key
from ..verification.requirements import requests_save
from ..unreal.contracts.identity import completed_mutations
from ..planning import work_plan
from ..planning.decision_review import continuation_summary
from ..memory.tool_memory import restore_tool_memory
from ..unreal.scene.program import SceneRun


def bootstrap(agent, task, read_only, turn):
    # Generated stage titles can narrow an explicit persistence obligation,
    # but must not introduce one. Automatic save is a separate operator policy.
    original = (agent.prompt_plan or {}).get('task', task)
    turn.persistence_task = task if requests_save(original, read_only=read_only) else ''
    prior_contract = agent._prior_discovery_contract()
    capabilities = agent._submit({"commands": [{"id": "capabilities", "action": "system.capabilities", "arguments": {}}]}, "capabilities")
    commands = capabilities.get("commands", [])
    if not capabilities.get("success") or not commands or not isinstance(commands[0].get("data"), dict):
        return {"success": False, "phase": "capabilities", "result": capabilities}
    turn.data = commands[0]["data"]
    if prior_contract and turn.data.get('contract_fingerprint') and prior_contract != turn.data['contract_fingerprint']:
        # The parent checkpoint and raw Unreal events retain the old reads.
        # Do not use old capabilities to deduplicate new native inspections.
        agent._event({'kind': 'discovery_invalidated', 'previous_contract': prior_contract,
                     'current_contract': turn.data['contract_fingerprint'],
                     'history_offset': len(agent._archived_reads) + len(agent.history)})
        agent._archived_reads.extend(agent.history)
        agent.history = []
        agent.attempt_start = 0
        agent.compaction = None
        agent.tool_memory = None
        agent.authoring_tools = None
    agent._world_evidence = [{"result": capabilities}]
    if agent.memory:
        from ..context import knowledge_scope
        agent.knowledge_scope = knowledge_scope(agent.transport.project_root, turn.data)
        instructions = getattr(agent.planner, 'project_instructions', None)
        if agent.knowledge_scope and instructions:
            for layer in instructions.get("layers", []):
                if layer['kind'] != 'trusted_system':
                    agent._event({'kind': 'project_instructions', 'source': layer['source'], 'sha256': layer['sha256'],
                                 'convention': layer['content'][:1400]})
    actions = turn.data.get("actions")
    if not isinstance(actions, list) or not actions or any(not isinstance(name, str) for name in actions):
        raise ValueError("Capabilities must advertise a non-empty action list")
    turn.catalog, agent.runtime_schemas = agent.runtime.tools.discover(agent, task, turn.data, actions, read_only)
    turn.available = agent.available_actions = agent.runtime.tools.allowed
    from ..diagnostics.health import task_readiness
    if hasattr(agent.transport, "reasoning_session"):
        required = {c["action"] for c in (turn.verify or {}).get("commands", [])}
        if not read_only:
            required.add("project.inspect_state")
        ready = task_readiness(agent.transport.project_root, agent.planner, turn.data, required_actions=required,
                               probe_generation=hasattr(agent.planner, "probe_capabilities")
                               and getattr(agent.planner, "profile", {}).get("probe_schema", True))
        agent._event({"kind": "readiness", "report": ready})
        if not ready["success"]:
            return {"success": False, "phase": "readiness", "readiness": ready, "error": "Task preflight failed"}
        if not read_only:
            from ..instructions import baseline_document
            doc = baseline_document(task, agent.run_authority)
            inventory = agent._submit(doc, "baseline")
            if not inventory.get("success") or not inventory.get("commands"):
                return {"success": False, "phase": "baseline", "error": "Could not inspect dirty packages"}
            agent._baseline = inventory["commands"][0].get("data") or {}
            agent._world_evidence.append({"result": inventory})
    from ..skills import activate_skills
    activate_skills(agent.planner, getattr(agent.transport, 'project_root', None), task,
                    turn.available, agent._event, enabled=agent.instructions_enabled and agent.skills_enabled)
    turn.play_requested = requests_play_verification(task) or bool(
        agent.prompt_plan and any(i.get('task_id') == agent.run_id and i.get('verification') == 'play'
                                for i in agent.prompt_plan['items']))
    if turn.play_requested and "gameplay.verify_startup" not in turn.available:
        return {"success": False, "phase": "unsupported",
                "error": "The requested Play verification is unavailable with the current runtime or read-only policy"}
    missing = missing_explicit_capability(task, turn.available)
    if missing:
        agent._event({'kind': 'missing_capability', 'action': 'level.delete_all_actors', 'error': missing})
        return {'success': False, 'phase': 'unsupported', 'error': missing}
    if turn.verify is not None:
        turn.verify = authorize(turn.verify, turn.available, read_only=True,
                           allow_play_verification=not read_only or agent.play_only)
        validate_runtime_commands(turn.verify['commands'], agent.runtime_schemas)
        if turn.verify.get("dry_run"):
            raise ValueError("Explicit verification must execute its checks")
        if not 1 <= len(turn.verify["commands"]) <= 20:
            raise ValueError("Explicit verification requires between 1 and 20 commands")
    if agent.criteria:
        validate_criteria(agent.criteria, turn.available)
        if turn.play_requested and not any(c["command"]["action"] == "gameplay.verify_startup" for c in agent.criteria):
            raise ValueError("This checkpoint lacks the requested Play criterion. Start a new task to plan the check.")
    agent.tool_memory = restore_tool_memory(agent.tool_memory, turn.catalog, events=agent.events)
    turn.context = {"capabilities": turn.data, "action_catalog": turn.catalog, "read_only": read_only, "play_only": agent.play_only,
               "previous_task": agent.previous_task, "play_requested": turn.play_requested}
    if hasattr(agent.planner, 'prepare_fast_path'):
        agent.planner._fast_recipe = None
        if not agent.resuming and not agent.previous_task:
            agent.planner.prepare_fast_path(task, turn.context)
    if agent.memory:
        from ..memory.procedures import recall
        import sqlite3
        try:
            agent.procedures = recall(project_root(agent.transport.project_root), task, turn.available)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
            agent._event(dict(kind='procedure_warning', error=str(exc)[:240]))
        if agent.parent_task_id and agent.parent_task_id in agent.memory.task_ids():
            turn.context["session_lineage"] = agent.memory.lineage_handoff(agent.parent_task_id)
        agent.memory_query = task
        agent.memory_lookup = {}
        turn.context["memory"] = agent.memory.recall(task, task_id=agent.parent_task_id, max_chars=1400, exclude_task_id=agent.run_id)


def _layout_stage(agent):
    return next((item for item in (agent.prompt_plan or {}).get('items', [])
                 if item.get('spatial') and item.get('task_id') == agent.run_id), None)


def _needs_reconciliation(agent):
    if not agent.resuming:
        return False
    if agent.scene_program or agent.changed:
        return True
    # An interrupted or unclassified write must go through reconciliation.
    # A previous attempt containing only authorised reads needs a fresh inventory.
    return any(e.get('kind') == 'external_request' or
               (e.get('kind') == 'unreal_request' and e.get('policy', {}).get('mutations') != 0)
               for e in agent.events)


def research(agent, task, read_only, turn):
    turn.research_phase = "reconcile" if agent.resuming else "research"
    if agent.recheck_only and agent.criteria:
        # A completed edit with an unobservable aspect needs fresh evidence,
        # never another authoring turn merely to repeat a successful write.
        return
    if agent.resuming and agent.criteria:
        turn.context['continuation'] = continuation_summary(agent.history, agent.criteria)
        turn.context['confirmed_changes'] = sorted(agent.changed)
        if agent.compaction:
            turn.context['compaction'] = agent.compaction
    agent._remaining()
    agent.step_count = 1
    if (_layout_stage(agent) and not read_only and not turn.verify and not turn.play_requested
            and not agent.criteria and not _needs_reconciliation(agent)
            and hasattr(agent.planner, 'prepare_spatial_plan')
            and {'level.inspect', 'level.create_primitive'} <= turn.available):
        # A known read has no side effects. Keep the real result in history
        # and pass this exact same inventory to the compiler.
        document = agent._normalize({'commands': [{'id': 'scene_inventory', 'action': 'level.inspect',
                                                   'arguments': {'limit': 5000}}]}, turn.available, True)
        observed = agent._submit(document, turn.research_phase)
        agent.history.append(dict(phase=turn.research_phase, document=document, result=observed))
        agent.last_execution = observed
        if observed.get('success'):
            turn.scene_inventory = observed
            return
    while True:
        research = agent._next_step(task, {**copy.deepcopy(turn.context), "phase": turn.research_phase, "criteria": copy.deepcopy(agent.criteria),
                                               'host_discovery': agent.resuming or not any(isinstance(h.get('result'), dict) and h.get('phase') not in {'tool_help', 'memory', 'recovery'} for h in agent.history),
                                               "history": agent._working_history(), "steps_remaining": agent.max_steps - agent.step_count + 1})
        agent._event({"kind": "agent_step", "index": agent.step_count - 1, "step": research})
        if isinstance(research, dict) and research.get('status') == 'unsupported' and not research.get('commands'):
            from ..planning.goal_execution import strategy
            if strategy(agent, 'research', research.get('reason', ''), available=turn.available) == 'alternative':
                agent._charge_discovery()
                continue
        if not isinstance(research, dict) or research.get("status") != "help":
            break
        agent._provide_help(research, turn.context, turn.catalog, turn.research_phase)
        agent._remaining()
    if not isinstance(research, dict):
        raise ValueError("Invalid research response")
    if research.get("status") == "clarify":
        return agent._clarification(research)
    if research.get("status") == "unsupported" and not research.get("commands"):
        return {"success": False, "phase": "unsupported", "error": research.get("reason", "Unsupported task")}
    if research.get("status") != "act":
        raise ValueError("The first step must inspect the project")
    document = agent._normalize({"commands": research.get("commands")}, turn.available, True)
    if all(c["action"].startswith("system.") for c in document["commands"]):
        raise ValueError("Research must inspect project state")
    preflight = agent._submit(dict(document, dry_run=True), turn.research_phase + "_preflight")
    if not preflight.get("success"):
        agent.history.append({'phase': turn.research_phase + '_preflight', 'document': document, 'result': preflight})
        if not hasattr(agent.planner, 'recover_step'):
            return {"success": False, "phase": "research", "result": preflight}
        observed = agent._recover_initial_read(turn.context, turn.available, turn.research_phase, preflight)
    else:
        observed = agent._submit(dict(document, dry_run=False), turn.research_phase)
        agent.history.append({"phase": turn.research_phase, "document": document, "result": observed})
    agent.last_execution = observed
    if not observed.get("success"):
        if not hasattr(agent.planner, 'recover_step'):
            return {"success": False, "phase": "research", "result": observed}
        observed = agent._recover_initial_read(turn.context, turn.available, turn.research_phase, observed)


def prepare(agent, task, read_only, turn):
    turn.bounded_plan = None
    turn.bounded_executed = False
    turn.reviewed_retry = False
    turn.scene = None
    scope = getattr(agent.planner, '_resolved_capability_scope', None) or {}
    planned_layout = _layout_stage(agent)
    spatial_request = ((planned_layout or scope.get('task') == task and scope.get('spatial'))
                       and not scope.get('playable') and not turn.play_requested
                       and hasattr(agent.planner, 'prepare_spatial_plan'))
    if agent.scene_program or (spatial_request and not agent.criteria and not read_only and not turn.verify
                              and {'level.create_primitive', 'level.inspect'} <= turn.available):
        if read_only or not {'level.create_primitive', 'level.inspect'} <= turn.available:
            raise ValueError('Saved spatial plan requires permitted scene creation and inspection')
        save = requests_save(turn.persistence_task, read_only=read_only)
        if save and 'project.save' not in turn.available:
            raise ValueError('Cannot persist the scene without project.save')
        current_world = (agent._baseline or {}).get('world') or turn.data.get('editor_world')
        if agent.scene_world and agent.scene_world != current_world:
            raise ValueError('Open the original spatial plan world before resuming: ' + agent.scene_world)
        agent.scene_world = current_world
        from ..verification.goal_checks import scene_requirement
        placement = bool(planned_layout and not planned_layout.get('relationships')
                         and not scene_requirement(task) and not scene_requirement(agent.prompt_plan['task']))
        turn.scene = SceneRun(agent, task, save, turn.catalog, placement=placement,
                              inventory=turn.scene_inventory)
        if agent.criteria and agent.criteria != turn.scene.criteria:
            raise ValueError('Saved spatial plan conflicts with fixed criteria')
        agent.criteria = validate_criteria(turn.scene.criteria, turn.available)
        agent.criteria_source = 'spatial_plan'
        agent._event({'kind': 'spatial_plan', 'groups': len(turn.scene.items), 'batches': len(turn.scene.batches)})
    if (not agent.criteria and not agent.resuming and not read_only
            and agent.step_count + 2 <= agent.max_steps and hasattr(agent.planner, 'prepare_bounded_plan')):
        review_context = {**turn.context, 'history': copy.deepcopy(agent.history)}
        review_context['relationships'] = any(i.get('relationships') and i.get('task_id') == agent.run_id
                                              for i in (agent.prompt_plan or {}).get('items', []))
        turn.bounded_plan = agent._plan("prepare_bounded_plan", task, review_context)
        if turn.bounded_plan:
            for attempt in range(2):
                agent._remaining()
                review = agent.planner.review_bounded_plan(task, copy.deepcopy(turn.bounded_plan), review_context)
                approved = review['verdict'] == 'matches' and not review.get('inspection')
                agent._event({'kind': 'plan_review', 'review': review, 'approved': approved,
                             'commands': turn.bounded_plan, 'attempt': attempt + 1})
                if approved:
                    break
                reason = 'Plan does not establish the requested outcome: ' + review['reason']
                if attempt:
                    return {'success': False, 'phase': 'plan_review', 'error': reason}
                probe = review.get('inspection')
                if probe:
                    probe_document = agent._normalize({'commands': [probe]}, turn.available, True)
                    seen_reads = {command_key(c) for entry in agent.history
                                  if 'preflight' not in entry.get('phase', '') and entry.get('result', {}).get('success')
                                  for c in entry.get('document', {}).get('commands', [])}
                    if command_key(probe_document['commands'][0]) not in seen_reads:
                        preflight = agent._submit(dict(probe_document, dry_run=True), 'recovery_inspect')
                        if preflight.get('success'):
                            inspected = agent._submit(probe_document, 'recovery_inspect')
                            agent.history.append({'phase': 'recovery_inspect', 'document': probe_document, 'result': inspected})
                review_context = {**review_context, 'history': copy.deepcopy(agent.history),
                                  'plan_revision': {'reason': review['reason'], 'rejected_commands': turn.bounded_plan}}
                revised = agent._plan("prepare_bounded_plan", task, review_context)
                if not revised or [command_key(c) for c in revised] == [command_key(c) for c in turn.bounded_plan]:
                    return {'success': False, 'phase': 'plan_review', 'error': reason}
                turn.bounded_plan = revised
            if turn.bounded_plan[0]['action'] == 'blueprint.create':
                from ..unreal.blueprint.plan import blueprint_criteria as compile_criteria
                agent.criteria_source = 'host_blueprint_plan'
            else:
                from ..unreal.scene.plan import scene_criteria
                def compile_criteria(goal, commands):
                    return scene_criteria(goal, commands, history=agent.history, scene_kind=getattr(agent.planner, '_last_scene_kind', None))
                agent.criteria_source = 'host_scene_plan'
            agent.criteria = validate_criteria(compile_criteria(task, turn.bounded_plan), turn.available)
            agent._event({'kind': 'task_preparation', 'preparation': {'status': 'ready', 'goal': task, 'criteria': agent.criteria}})
            agent._persist()
    if not agent.criteria:
        preparation_context = {**copy.deepcopy(turn.context), "phase": turn.research_phase, "criteria": [], "history": copy.deepcopy(agent.history)}
        inspected = {command_key(c) for entry in ([] if agent.replanning else agent.history) for c in entry.get("document", {}).get("commands", [])}
        inspection_rounds = 0 if agent.replanning else sum(entry.get("phase") == "criteria_inspection" for entry in agent.history)
        repeated = False
        while True:
            remaining = max(0, agent.max_inspection_rounds - inspection_rounds)
            preparation_context["inspection_rounds_remaining"] = remaining
            preparation_context["commands_remaining"] = agent.max_commands - agent.command_count
            preparation_context["repeated_inspection"] = repeated
            preparation_context['observed_actor_classes'] = sorted(observed_actor_classes(
                [event['result'] for event in agent.events if event.get('kind') == 'unreal_response']))
            try:
                preparation = agent._plan("prepare_task", task, preparation_context)
            except PlanningFailure as exc:
                agent._recover(preparation_context, failure(getattr(exc, 'category', 'criteria_protocol'), exc))
                continue
            validate_preparation(preparation)
            from ..planning.goal_execution import strategy
            if (preparation['status'] == 'ready' and not preparation.get('verification_gaps')
                    and len(preparation['criteria']) > 1
                    and not getattr(agent.planner, '_fast_recipe', None)
                    and strategy(agent, 'draft', draft=preparation['criteria']) == 'revise'):
                agent._event(dict(kind='draft_revised', previous=preparation['criteria']))
                continue
            if (preparation['status'] == 'unsupported' and strategy(
                    agent, 'preparation', preparation.get('reason', ''), available=turn.available) == 'alternative'):
                preparation_context['verification_obstacle'] = preparation.get('reason', '')[:600]
                continue
            agent._event({"kind": "task_preparation", "preparation": preparation})
            if preparation["status"] != "inspect":
                break
            if not remaining:
                return {"success": False, "phase": "criteria_inspection",
                        "error": f"Planner requested more reads after {inspection_rounds} inspection rounds"}
            document = agent._normalize({"commands": preparation["inspection"]}, turn.available, True)
            fresh = []
            for command in document["commands"]:
                key = command_key(command)
                if key not in inspected:
                    fresh.append(command)
                    inspected.add(key)
            if not fresh:
                if repeated:
                    return {"success": False, "phase": "criteria_inspection", "error": "Planner repeated an inspection without requesting new evidence"}
                repeated = True
                agent._event({"kind": "inspection_repeated"})
                continue
            repeated = False
            document["commands"] = fresh
            observed = agent._submit(document, "research")
            agent.history.append({"phase": "criteria_inspection", "document": document, "result": observed})
            preparation_context["history"] = copy.deepcopy(agent.history)
            inspection_rounds += 1
            agent._persist()
        if preparation["status"] == "clarify":
            return agent._clarification(preparation)
        if preparation["status"] == "unsupported":
            return {"success": False, "phase": "unsupported", "error": preparation.get("reason") or "Task cannot be fulfilled and checked with available tools"}
        criteria = validate_criteria(preparation["criteria"], turn.available)
        if turn.play_requested and not any(
                criterion["command"]["action"] == "gameplay.verify_startup" for criterion in criteria):
            raise ValueError("The requested Play test is missing from acceptance criteria")
        agent.criteria = copy.deepcopy(criteria)
        agent.criteria_source = 'host_recipe' if getattr(agent.planner, '_fast_recipe', None) is not None else 'model'
        from ..unreal.recipes import coverage_errors
        missing = coverage_errors(task, agent.criteria, agent.history)
        if missing:
            raise ValueError('; '.join(missing))
        agent.verification_gaps = copy.deepcopy(preparation.get('verification_gaps', []))
        agent._persist()
    if agent.verification_gaps:
        turn.context['verification_gaps'] = copy.deepcopy(agent.verification_gaps)
    validate_runtime_commands([criterion['command'] for criterion in effective_criteria(agent.criteria, agent.probe_overrides)],
                              agent.runtime_schemas)


def initialize(agent, task, read_only, turn):
    turn.phase = "action"
    turn.write_actions = {m["name"] for m in turn.catalog if m.get("mutates") or m.get("mutating")}
    if turn.scene:
        agent.active_plan = work_plan.publish(agent.criteria, turn.write_actions, agent.active_plan,
            reason='Spatial layout', milestones=turn.scene.items)
        turn.scene.advance(agent)
        agent._event({'kind': 'plan_published', 'plan': agent.active_plan})
    elif not agent.active_plan or agent.replanning or work_plan.refresh_default(agent.active_plan, turn.write_actions):
        agent.active_plan = work_plan.publish(agent.criteria, turn.write_actions, agent.active_plan,
            reason="User clarification" if agent.replanning else "Fixed acceptance criteria")
        agent._event({"kind": "plan_published", "plan": agent.active_plan})
    turn.mutations = completed_mutations(agent.events)
    turn.requested_evidence = None
    turn.edited_since_check = False
    turn.best_passed = 0
    turn.decision_feedback = None
    turn.reviewed_stops = set()
    turn.redirected_reads = set()
    turn.last_objective = None
    turn.working_matches = set()
    turn.focus_announced = False
    turn.focused_steps = 0
    turn.contract_switched = False
    turn.pending_repair = None
    turn.program = None
    turn.compile_pending = False
    turn.last_batch = None
    turn.implementation_feedback = None
    turn.checkpoints = set()
    turn.final_proof = agent.recheck_only
    turn.budget_reason = ("Recheck completed work without replaying edits" if agent.recheck_only
                          else "Execution step budget exhausted")
