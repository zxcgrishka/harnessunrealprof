"""Operator decisions for a single validated Unreal batch."""
import copy

from .action_contract import is_mutating
from .control import signature


MODES = ("auto", "review", "plan", "read-only")


class ApprovalStop(Exception):
    def __init__(self, phase, proposal):
        self.phase = phase
        self.proposal = proposal
        super().__init__("Operator declined this batch" if phase == "approval_denied"
                         else "Awaiting operator review before execution")


def review_batch(document, criteria, mode, approve, emit):
    if mode == "auto" or document.get("dry_run"):
        return
    commands = document["commands"]
    writes = [c["id"] for c in commands if is_mutating(c)]
    if not writes:
        return
    proposal = {"commands": copy.deepcopy(commands), "write_ids": writes,
                "criteria": copy.deepcopy(criteria), "batch_id": signature(commands)}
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
    if (report.get("phase") != "approval_required" or not batch_id
            or expected.get("batch_id") != batch_id or signature(expected.get("commands")) != batch_id):
        raise ValueError("Approval must match the pending task's full batch_id")
    consumed = False

    def decide(proposal):
        nonlocal consumed
        if consumed or proposal != expected:
            return None
        consumed = True
        return True

    return decide
