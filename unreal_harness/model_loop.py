"""Engine-independent, bounded phase scheduler."""
from dataclasses import dataclass
from typing import Callable, Protocol, Tuple
from .session.loop_state import Next


class Attempt(Protocol):
    step_count: int
    max_steps: int


@dataclass(frozen=True)
class Workflow:
    prepare: Tuple[Callable, ...]
    decide: Callable
    verify: Callable
    execute: Callable
    create_state: Callable
    pending_work: Callable


def run_model_loop(agent: Attempt, task, *, read_only, verify, workflow: Workflow):
    turn = workflow.create_state(verify=verify)
    agent.loop_state = turn
    for handler in workflow.prepare:
        turn.handler = handler.__name__
        result = handler(agent, task, read_only, turn)
        if result is not None:
            return result
    handlers = {Next.DECIDE: workflow.decide, Next.VERIFY: workflow.verify, Next.EXECUTE: workflow.execute}
    transition = Next.DECIDE
    while transition is not Next.EXHAUSTED:
        if transition is Next.DECIDE and agent.step_count >= agent.max_steps and not workflow.pending_work(turn):
            break
        handler = handlers[transition]
        turn.handler = handler.__name__
        outcome = handler(agent, task, read_only, turn)
        if isinstance(outcome, dict):
            return outcome
        if not isinstance(outcome, Next):
            raise TypeError(f"Invalid phase result from {turn.handler}")
        transition = outcome
    return {"success": False, "phase": "budget", "error": "Step budget exhausted before task acceptance passed"}
