"""Mandatory review and hooks shared by all effectful providers."""
from ..diagnostics.observability import redact
from ..security.permissions import review_batch, requires_write_permission


def before_call(agent, document, phase):
    if not document.get("dry_run") and any(requires_write_permission(c) for c in document["commands"]):
        if agent.review_assignments is not None:
            from ..subagents import review_snapshot
            snapshot = {"commands": document["commands"], "criteria": agent.criteria,
                        "plan": agent.active_plan, "latest_observation": agent.last_execution}
            snapshot = redact(snapshot, (getattr(agent.planner, "api_key", None),))
            report = review_snapshot(agent.task, snapshot, agent.review_assignments, agent.snapshot_reviewer)
            agent._event({"kind": "snapshot_review", "report": report})
            if not report["success"]:
                raise ValueError("Independent reviewers did not approve the proposed changes")
        agent._lifecycle("permission_request", {"document": document, "phase": phase, "mode": agent.mode})
    review_batch(document, agent.criteria, agent.mode, agent.approve, agent._event, plan=agent.active_plan)
    agent._hooks("before_action", document=document, phase=phase)
    agent._check_pause()
    return agent._remaining()
