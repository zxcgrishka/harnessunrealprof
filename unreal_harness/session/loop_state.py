from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional


class Next(Enum):
    DECIDE = auto()
    VERIFY = auto()
    EXECUTE = auto()
    EXHAUSTED = auto()


@dataclass
class LoopState:
    scene_inventory: Optional[dict] = None
    persistence_task: str = ''
    # Private to one attempt. On resume all live reads must be reconciled.
    authoring: bool = False
    available: Optional[frozenset] = None
    handler: str = 'bootstrap'
    best_passed: int = 0
    bounded_executed: bool = False
    bounded_plan: Optional[list] = None
    budget_reason: Optional[str] = None
    catalog: Optional[list] = None
    checkpoints: Optional[set] = None
    compile_pending: bool = False
    context: Optional[dict] = None
    contract_switched: bool = False
    data: Optional[dict] = None
    decision_feedback: object = None
    edited_since_check: bool = False
    final_proof: bool = False
    focus_announced: bool = False
    focused_steps: int = 0
    generated: bool = False
    implementation_feedback: object = None
    index: int = 0
    last_batch: object = None
    last_objective: object = None
    mutations: object = None
    pending_repair: object = None
    phase: Optional[str] = None
    play_requested: bool = False
    program: Optional[dict] = None
    redirected_reads: Optional[set] = None
    requested_evidence: object = None
    research_phase: Optional[str] = None
    reviewed_retry: bool = False
    reviewed_stops: Optional[set] = None
    scene: object = None
    step: Optional[dict] = None
    verify: Optional[dict] = None
    working_matches: Optional[set] = None
    write_actions: Optional[set] = None

    def snapshot(self):
        return dict(version=1, handler=self.handler, phase=self.phase, index=self.index,
                    compile_pending=self.compile_pending, graph_pending=self.program is not None,
                    proof_pending=self.final_proof, repair_pending=self.pending_repair is not None)
