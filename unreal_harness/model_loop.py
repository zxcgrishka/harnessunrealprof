"""Only phase handlers perform work. This loop owns their transition order."""
from .loop_state import LoopState, Next
from .phases.preparation import bootstrap, research, prepare, initialize
from .phases.decision import decide
from .phases.verification import verify_outcome
from .phases.execution import execute

def run_model_loop(agent, task, *, read_only, verify):
    turn = LoopState(verify=verify)
    agent.loop_state = turn
    for handler in (bootstrap, research, prepare, initialize):
        turn.handler = handler.__name__
        result = handler(agent, task, read_only, turn)
        if result is not None:
            return result
    handlers = {Next.DECIDE: decide, Next.VERIFY: verify_outcome, Next.EXECUTE: execute}
    transition = Next.DECIDE
    while transition is not Next.EXHAUSTED:
        if transition is Next.DECIDE and (agent.step_count >= agent.max_steps
                                        and not turn.final_proof and turn.program is None):
            break
        handler = handlers[transition]
        turn.handler = handler.__name__
        outcome = handler(agent, task, read_only, turn)
        if isinstance(outcome, dict):
            return outcome
        transition = outcome
    return {"success": False, "phase": "budget", "error": "Step budget exhausted before task acceptance passed"}
