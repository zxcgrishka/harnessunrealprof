"""Append-only events and durable session checkpoints."""
import copy
import time
from .session.paths import project_root
from .memory.store import now
from .diagnostics.observability import redact
from .session.projection import derive_state
from .session.store import save_task

def record(agent, event):
    if event.get("kind") == "model_request":
        agent._check_pause()
    # Lossless sharing in a single provider request must never evict history.
    if (event.get("kind") == "context_compaction" and event.get('reason') == 'session_history'
            and len(agent.history) > 4):
        boundary = len(agent.history) - 4
        if boundary > (agent.compaction or {}).get("history_offset", 0):
            control = derive_state(agent.task, agent.events, agent.criteria)
            from .context import SessionCompactor
            summary = SessionCompactor().compact({
                'task': agent.task, 'task_id': agent.run_id, 'events': agent.events, 'history': agent.history,
                'criteria': agent.criteria, 'authority': agent.run_authority, 'active_plan': agent.active_plan,
                'report': control}, keep=4, previous=agent.compaction)
            agent.compaction = {**summary,
                "history_offset": boundary, "archive_task_id": agent.run_id, "event_count": len(agent.events),
                "outstanding_requests": list(control.get("pending_requests", [])),
                "remaining_checks": control.get("remaining_checks", []),
                "confirmed_changes": sorted(agent.changed),
                "plan_revision": (agent.active_plan or {}).get("revision"),
                "decisions": [{"seq": seq, "batch_id": e["batch_id"], "approved": e["approved"]}
                              for seq, e in enumerate(agent.events) if e.get("kind") == "approval_decision"][-8:],
                "last_failure": control.get("last_error"),
            }
            event = dict(event, boundary=agent.compaction)
    event = redact(event, (getattr(agent.planner, 'api_key', None),))
    agent.events.append({"elapsed_seconds": round(time.monotonic() - agent.started, 3), "recorded_at": now(), **copy.deepcopy(event)})
    agent._persist()
    if agent.progress_callback:
        agent.progress_callback({**copy.deepcopy(agent.events[-1]), "task_id": agent.run_id, "seq": len(agent.events) - 1})

def persist(agent):
    if agent.audit_path and agent.persistence_ready:
        agent.audit_path.parent.mkdir(parents=True, exist_ok=True)

        state = {"schema_version": 1, "project": str(project_root(agent.transport.project_root)),
                                        "status": agent.status, "parent_task_id": agent.parent_task_id, "permissions": agent.mode,
                                        "instructions_enabled": agent.instructions_enabled, "skills_enabled": agent.skills_enabled,
                                        "authority": agent.run_authority, "compaction": agent.compaction,
                                        "system_policy_hash": agent.system_policy_hash,
                                        "instruction_scopes": list(map(str, agent.run_scopes)),
                                        "read_only": agent.original_read_only, "play_only": agent.play_only, "verify": agent.verify,
                                        "hooks": agent.hooks.settings(),
                                        "previous_task": agent.previous_task, "active_plan": agent.active_plan,
                                        "prompt_plan": agent.prompt_plan,
                                        "tool_memory": agent.tool_memory,
                                        "scene_program": agent.scene_program,
                                        "scene_world": agent.scene_world,
                                        "task_id": agent.run_id, "task": agent.original_input, "criteria": agent.criteria,
                                        "prompt_stage": agent.task,
                                        'criteria_source': agent.criteria_source,
                                        'verification_gaps': agent.verification_gaps,
                                        "probe_overrides": agent.probe_overrides,
                                        "history": agent.history, "events": agent.events, "report": agent.report,
                                        "control": derive_state(agent.task, agent.events, agent.criteria)}
        if getattr(agent, 'loop_state', None) is not None:
            state['loop_state'] = agent.loop_state.snapshot()
        state['goal_usage'] = agent._goal_usage()
        state['knowledge_scope'] = agent.knowledge_scope
        state['authoring_progress'] = agent.progress_guard.export_state()
        state['authoring_tools'] = agent.authoring_tools
        secrets = (getattr(agent.planner, 'api_key', None),)
        state.pop('events')
        state.pop('history')
        state = redact(state, secrets)
        history = agent._archived_reads + agent.history if agent._archived_reads else agent.history
        agent._safe_history.extend(redact(history[len(agent._safe_history):], secrets))
        state.update(events=agent.events, history=agent._safe_history)
        save_task(agent.transport.project_root, state, cursor=agent._cursor)
        if agent.memory and not agent._hook_depth and (agent.status == "running" or agent._memory_summary_approved):
            agent.memory.save(state, incremental=True)
