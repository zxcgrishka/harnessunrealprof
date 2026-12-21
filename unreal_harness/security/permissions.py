"""Operator decisions for a single validated Unreal batch."""
import copy

from ..unreal.contracts.action_contract import is_mutating
from ..security import signature


MODES = ("auto", "review", "plan", "read-only")


def requires_write_permission(command):
    """External servers cannot grant themselves read-only status."""
    return str(command.get('action', '')).startswith('mcp.') or is_mutating(command)


class ApprovalStop(Exception):
    def __init__(self, phase, proposal):
        self.phase = phase
        self.proposal = proposal
        super().__init__("Operator declined this batch" if phase == "approval_denied"
                         else "Awaiting operator review before execution")


def review_batch(document, criteria, mode, approve, emit, *, plan=None):
    if mode == "auto" or document.get("dry_run"):
        return
    commands = document["commands"]
    writes = [c["id"] for c in commands if requires_write_permission(c)]
    if not writes:
        return
    proposal = {"commands": copy.deepcopy(commands), "write_ids": writes,
                "criteria": copy.deepcopy(criteria), "batch_id": signature(commands)}
    if plan:
        proposal["plan_revision"] = plan["revision"]
        proposal["milestone"] = next((i["title"] for i in plan["items"] if i["status"] == "active"), None)
        proposal["plan_hash"] = signature(plan)
        proposal["batch_id"] = signature([commands, proposal["plan_hash"]])
    if document.get("auto_save"):
        proposal["auto_save"] = True
        proposal["batch_id"] = signature([proposal["batch_id"], {"auto_save": True}])
    emit({"kind": "approval_requested", "mode": mode, "proposal": proposal})
    if mode != "review" or approve is None:
        raise ApprovalStop("approval_required", proposal)
    decision = approve(copy.deepcopy(proposal))
    if decision is None:
        raise ApprovalStop("approval_required", proposal)
    accepted = decision is True
    emit({"kind": "approval_decision", "batch_id": proposal["batch_id"], "approved": accepted})
    if not accepted:
        raise ApprovalStop("approval_denied", proposal)


def approve_once(state, batch_id):
    """Grant one matching batch in a specific pending task. Never execute stored JSON."""
    report = state["report"]
    expected = report.get("proposal", {})
    signed = expected.get("commands")
    if "plan_hash" in expected:
        if signature(state.get("active_plan")) != expected["plan_hash"]:
            raise ValueError("Plan changed since approval was requested")
        signed = [signed, expected["plan_hash"]]
    if expected.get("auto_save"):
        signed = [signature(signed), {"auto_save": True}]
    if (report.get("phase") != "approval_required" or not batch_id
            or expected.get("batch_id") != batch_id or signature(signed) != batch_id):
        raise ValueError("Approval must match the pending task's full batch_id")
    consumed = False

    def decide(proposal):
        nonlocal consumed
        if consumed or proposal != expected:
            return None
        consumed = True
        return True

    return decide
