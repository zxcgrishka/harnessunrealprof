"""Unreal policy, review, native receipts and reconciliation."""
import copy
import uuid
from ..unreal.contracts.action_contract import is_mutating, expand_document_recipes
from ..execution.transport import UnrealExecutionError, validate_response
from ..hooks import HookError
from ..unreal.contracts.compatibility import validate_runtime_commands
from ..policy import authorize
from .policy import before_call
from ..verification.requirements import guard_writes
from ..unreal.spatial.dimensions import validate_dimension_plan

def dispatch(agent, document, phase):
    agent._check_pause()
    if agent._goal_usage()['attempts'] > 32:
        raise RuntimeError("Whole-goal limit of 32 attempts reached")
    document = copy.deepcopy(document)
    document.pop("auto_save", None)
    document.pop("auto_save_owned_packages", None)
    if phase != 'visual_inspect':
        document.pop('viewport_capture', None)
    if phase == 'baseline':
        agent._auto_saved_packages = set()
    document["run_id"] = uuid.uuid4().hex
    try:
        settings = getattr(agent.planner, 'profile', {})
        document = authorize(document, agent.available_actions,
                             read_only=agent.read_only or phase in {'research', 'research_preflight', 'reconcile', 'reconcile_preflight', 'acceptance', 'explicit_verification', 'recovery_inspect', 'incremental_verification'},
                             allow_play_verification=(not agent.read_only or agent.play_only)
                             and phase in {'acceptance', 'explicit_verification', 'incremental_verification'},
                             max_mutations=settings.get('max_mutations'), max_reads=settings.get('max_reads'))
        guard_writes(agent.task, document['commands'], agent.history[agent.attempt_start:])
        from ..policy import forbids_play
        from ..verification.requirements import forbids_save
        original = agent.prompt_plan['task'] if agent.prompt_plan else agent.task
        if (forbids_play(original) or forbids_play(agent.task)) and any(
                c['action'] == 'gameplay.verify_startup' for c in document['commands']):
            raise ValueError('The request forbids starting Play')
        no_save = forbids_save(original) or forbids_save(agent.task)
        if original != agent.task and forbids_save(original):
            guard_writes(original, document['commands'], agent.history[agent.attempt_start:])
        if agent.run_authority is not None:
            from ..instructions import validate_authority
            validate_authority(document, agent.run_authority)
        validate_runtime_commands(document['commands'], agent.runtime_schemas)
        if agent.auto_save and not no_save and agent.run_authority is None and not document.get('dry_run') and any(
            is_mutating(command) and command['action'] not in {'gameplay.verify_startup', 'level.open'}
            for command in document['commands']
        ):
            document['auto_save'] = True
            document['auto_save_owned_packages'] = sorted(getattr(agent, '_auto_saved_packages', set()))
            world = (agent._baseline or {}).get('world') or ''
            if world.startswith('/Temp/') and any(
                is_mutating(command) and command['action'].startswith('level.')
                for command in document['commands']
            ):
                raise ValueError('Сохраните текущий уровень через Ctrl+S в Unreal и продолжите задачу через /resume.')
        if agent._baseline is not None:
            from ..instructions import validate_write_baseline
            expanded = expand_document_recipes(document)[0]
            baseline = agent._review_resume_targets(expanded)
            validate_write_baseline(expanded, baseline, agent.run_authority)
    except ValueError as exc:
        agent._event({'kind': 'policy_rejected', 'phase': phase, 'category': 'permissions', 'error': str(exc)})
        raise
    expanded_commands = expand_document_recipes(document)[0]["commands"]
    dimension_errors = validate_dimension_plan(agent.task, expanded_commands, history=agent.history)
    if dimension_errors:
        agent._event({"kind": "dimension_plan_rejected", "phase": phase, "errors": dimension_errors})
        raise ValueError("Independent dimension validation: " + "; ".join(dimension_errors))
    count = len(expanded_commands)
    if agent.command_count + count > agent.max_commands:
        raise RuntimeError("Task command budget exhausted")
    remaining = before_call(agent, document, phase)
    if not document.get('dry_run') and expanded_commands and expanded_commands[0]['action'] == 'gameplay.verify_startup':
        from ..unreal.contracts.action_contract import play_duration
        seconds = play_duration(expanded_commands[0]['arguments'].get('steps', []))
        if (seconds > 0 and hasattr(agent.transport, 'reasoning_session')
                and seconds + 25 > min(getattr(agent.transport, 'timeout', remaining), remaining)):
            raise ValueError(f'Play requires {seconds + 25:g}s including startup and shutdown. '
                             'Reduce step durations or increase the transport and task timeouts.')
    agent.command_count += count
    agent._event({"kind": "unreal_request", "phase": phase, "document": document,
                 'policy': {'allowed': True, 'read_only': agent.read_only, 'mutations': sum(is_mutating(c) for c in document['commands'])}})
    try:
        result = agent.transport.submit(document, timeout=min(getattr(agent.transport, "timeout", remaining), remaining))
        call = getattr(agent.planner, '_previous_call', None)
        if call and not document.get('dry_run'):
            call[1].update(execution='succeeded' if result.get('success') else 'failed',
                           run_id=document['run_id'], commands=[{'id': c.get('id'), 'success': c.get('success'),
                           'skipped': c.get('skipped', False)} for c in result.get('commands', [])])
    except (UnrealExecutionError, OSError) as exc:
        raise RuntimeError("Execution status is unknown; task stopped without retry: " + str(exc)) from exc
    validate_response(result, document, correlation=False)
    if any(row.get('execution_status') == 'unknown' for row in [result, *result.get('commands', [])]):
        raise RuntimeError('Execution status is unknown; task stopped without retry')
    if document.get('auto_save') and not document.get('dry_run'):
        owned = getattr(agent, '_auto_saved_packages', set())
        for command in result.get('commands', []):
            if command.get('success') and not command.get('skipped'):
                owned.update(command.get('auto_saved_packages', []))
        agent._auto_saved_packages = owned
    if not document.get('dry_run') and phase not in {'capabilities', 'baseline'}:
        agent.discovery.observe(result)
    if (agent._baseline is not None and result['success'] and not document.get('dry_run')
            and document['commands'][0]['action'] == 'level.open'):
        agent._baseline = dict(agent._baseline, world=result['commands'][0]['data']['world'])
    agent.changed.update(result.get("changed_objects", []))
    if not document.get('dry_run'):
        for row in result.get('commands', []):
            if row.get('action') != 'blueprint.edit' or not row.get('success') or row.get('skipped'):
                continue
            for gap in (row.get('data') or {}).get('verification_gaps', []):
                if gap not in agent.verification_gaps:
                    agent.verification_gaps.append(copy.deepcopy(gap))
    if agent.prompt_plan and result.get('changed_objects') and not document.get('dry_run'):
        from ..planning.goal_execution import invalidate
        invalidate(agent.prompt_plan, result['changed_objects'])
    agent._event({"kind": "unreal_response", "phase": phase, "request_id": document["run_id"], "result": result,
                 'category': None if result['success'] else 'unreal_execution'})
    if not document.get("dry_run") and phase in {"research", "reconcile", "action", "recovery_inspect"}:
        agent.last_execution = copy.deepcopy(result)
    if not result["success"]:
        errors = agent._hooks("on_error", scope="batch", document=document, phase=phase, result=result, best_effort=True)
        if errors:
            agent._event({"kind": "hook_notification_errors", "errors": errors})
    try:
        agent._hooks("after_action", document=document, phase=phase, result=result)
    except HookError:
        agent.history.append({"phase": phase, "document": document, "result": result, "hook_failed": True})
        agent._persist()
        raise
    return result
