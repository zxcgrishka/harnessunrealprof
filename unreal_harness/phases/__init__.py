"""Unreal workflow adapter. The scheduler has no dependency on this package."""
from ..model_loop import Workflow
from ..session.loop_state import LoopState
from .preparation import bootstrap, research, prepare, initialize
from .decision import decide
from .execution import execute
from .verification import verify_outcome


def pending_work(state):
    return state.final_proof or state.program is not None


UNREAL_WORKFLOW = Workflow(prepare=(bootstrap, research, prepare, initialize), decide=decide,
                           verify=verify_outcome, execute=execute, create_state=LoopState,
                           pending_work=pending_work)
