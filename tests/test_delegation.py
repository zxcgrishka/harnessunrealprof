import threading
import unittest

from unreal_harness.subagents import review_snapshot
from unreal_harness.session.agent import TaskAgent
from test_task_agent import World, Planner, RESEARCH, CREATE, FINISH


ASSIGNMENTS = [{"worker_id": "a", "ownership": ["geometry"]}, {"worker_id": "b", "ownership": ["naming"]}]
APPROVE = {"verdict": "approve", "summary": "Checked", "evidence_refs": ["/commands/0"]}


class SnapshotTests(unittest.TestCase):
    def test_independent_copies_and_concurrent_review(self):
        barrier = threading.Barrier(2)
        snapshot = {"commands": [1]}
        def reviewer(task, data, assignment):
            data["commands"][0] = assignment["worker_id"]
            barrier.wait(timeout=3)
            self.assertEqual(data["commands"][0], assignment["worker_id"])
            return APPROVE
        result = review_snapshot("test", snapshot, ASSIGNMENTS, reviewer)
        self.assertTrue(result["success"], result)
        self.assertEqual(snapshot["commands"], [1])

    def test_conflicting_owners_and_invalid_evidence_block_submission(self):
        for assignments, reply in [
                ([ASSIGNMENTS[0], dict(ASSIGNMENTS[1], ownership=["geometry"])], APPROVE),
                (ASSIGNMENTS, dict(APPROVE, evidence_refs=["/missing"])),
                (ASSIGNMENTS, dict(APPROVE, verdict="revise"))]:
            world = World()
            agent = TaskAgent(world, Planner([RESEARCH, CREATE, FINISH]), review_assignments=assignments,
                              snapshot_reviewer=lambda *args: reply)
            self.assertFalse(agent.run("create folder")["success"])
            self.assertEqual(world.folders, {"/Game"})
            self.assertTrue(any(e["kind"] == "snapshot_review" for e in agent.events))
