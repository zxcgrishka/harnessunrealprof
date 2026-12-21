import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from test_task_agent import CREATE, FINISH, RESEARCH, Planner, World, act
from unreal_harness.cli import main
from unreal_harness.session.agent import TaskAgent
from unreal_harness.session.store import load_task
from unreal_harness.security.permissions import approve_once
from unreal_harness.session.control import request_pause
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.instructions import read_instructions


class OperatorTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.world = World(self.root)

    def test_plan_pauses_after_dry_run_resume_requires_review_again(self):
        approve = Mock(return_value=True)
        report = TaskAgent(self.world, Planner([RESEARCH, CREATE]), permissions="plan", approve=approve).run("create folder")
        self.assertEqual(report["outcome"], "awaiting_approval", report)
        self.assertTrue(self.world.documents[-1]["dry_run"])
        approve.assert_not_called()
        self.assertEqual(self.world.folders, {"/Game"})
        checkpoint = load_task(self.root, report["task_id"])
        self.assertEqual(checkpoint["report"]["proposal"]["commands"], CREATE["commands"])
        paused = TaskAgent(self.world, Planner([RESEARCH, CREATE])).resume(report["task_id"])
        self.assertEqual(paused["phase"], "approval_required", paused)
        planner = Planner([RESEARCH, CREATE, FINISH])
        resumed = TaskAgent(self.world, planner, approve=approve).resume(paused["task_id"])
        self.assertNotIn("pending_proposal", planner.contexts[0])
        self.assertEqual(planner.contexts[1]["pending_proposal"], CREATE["commands"])
        self.assertNotIn("pending_proposal", planner.contexts[2])
        self.assertTrue(resumed["success"], resumed)
        approve.assert_called_once_with(report["proposal"])
        self.assertEqual(self.world.folders, {"/Game", "/Game/Target"})

    def test_decision_is_per_batch_and_cannot_edit_the_document(self):
        def decide(proposal):
            original = proposal["commands"][0]["arguments"]["path"]
            proposal["commands"][0]["arguments"]["path"] = "/Game/Other"
            return original == "/Game/Target"
        planner = Planner([RESEARCH, CREATE, act("content.create_folder", {"path": "/Game/Second"})])
        report = TaskAgent(self.world, planner, permissions="review", approve=decide).run("create folders")
        self.assertEqual(report["phase"], "approval_denied")
        self.assertTrue(report["partial_changes"])
        self.assertEqual(self.world.folders, {"/Game", "/Game/Target"})
        self.assertEqual(report["proposal"]["commands"][0]["arguments"]["path"], "/Game/Second")

    def test_read_only_never_offers_a_write(self):
        approve = Mock(return_value=True)
        result = TaskAgent(self.world, Planner([RESEARCH, CREATE]), permissions="read-only", approve=approve).run("create folder")
        self.assertFalse(result["success"])
        approve.assert_not_called()
        self.assertFalse(any(c["action"] == "content.create_folder" for d in self.world.documents for c in d["commands"]))

    def test_exact_approval_cannot_apply_a_revised_or_second_batch(self):
        planned = TaskAgent(self.world, Planner([RESEARCH, CREATE]), permissions="plan").run("create folder")
        state = load_task(self.root, planned["task_id"])
        with self.assertRaises(ValueError):
            approve_once(state, "wrong")
        approve = approve_once(state, planned["proposal"]["batch_id"])
        changed = act("content.create_folder", {"path": "/Game/Other"})
        result = TaskAgent(self.world, Planner([RESEARCH, changed]), approve=approve).resume(planned["task_id"])
        self.assertEqual(result["phase"], "approval_required")
        self.assertEqual(self.world.folders, {"/Game"})
        result = TaskAgent(self.world, Planner([RESEARCH, CREATE, changed]), approve=approve).resume(planned["task_id"])
        self.assertEqual(result["phase"], "approval_required")
        self.assertEqual(self.world.folders, {"/Game", "/Game/Target"})

    def test_pause_after_preflight_does_not_create_unknown_request(self):
        def pause(event):
            if event["kind"] == "unreal_response" and event["phase"] == "preflight":
                request_pause(self.root, event["task_id"])
        stopped = TaskAgent(self.world, Planner([RESEARCH, CREATE]), progress_callback=pause).run("create folder")
        self.assertEqual(stopped["phase"], "paused")
        self.assertEqual(self.world.folders, {"/Game"})
        with self.assertRaises(ValueError):
            request_pause(self.root, stopped["task_id"])
        result = TaskAgent(self.world, Planner([RESEARCH, CREATE, FINISH])).resume(stopped["task_id"])
        self.assertTrue(result["success"], result)

    def test_clarification_is_a_checkpoint_and_keeps_permissions(self):
        question = {"status": "clarify", "reason": "Which folder?", "commands": []}
        agent = TaskAgent(self.world, Planner([RESEARCH, question]), permissions="review")
        report = agent.run("create a folder")
        self.assertEqual(report["phase"], "clarification")
        with self.assertRaisesRegex(ValueError, "Which folder"):
            agent.resume(report["task_id"])
        planner = Planner([RESEARCH, CREATE])
        result = TaskAgent(self.world, planner).resume(report["task_id"], answer="/Game/Target")
        self.assertEqual(result["phase"], "approval_required")
        self.assertEqual(planner.contexts[0]["phase"], "reconcile")
        self.assertIn("/Game/Target", load_task(self.root, result["task_id"])["task"])
        self.assertEqual(self.world.folders, {"/Game"})

    def test_clarification_cannot_carry_commands(self):
        question = dict(CREATE, status="clarify", reason="Which folder?")
        result = TaskAgent(self.world, Planner([question])).run("create a folder")
        self.assertFalse(result["success"])
        self.assertNotEqual(result["phase"], "clarification")
        self.assertEqual(self.world.folders, {"/Game"})

    def test_requested_visual_evidence_is_mandatory_even_if_criteria_pass(self):
        result = TaskAgent(self.world, Planner([RESEARCH, CREATE, FINISH])).run("create folder and check the viewport")
        self.assertFalse(result["success"])
        self.assertEqual(result["visual_review"]["status"], "unavailable")
        self.assertEqual(result["remaining_checks"], ["host_visual"])

    def test_instructions_reach_model_as_bounded_project_data(self):
        path = self.root / "AGENTS.md"
        path.write_text("Materials in /Game/Art\napi_key=fixture-key", encoding="utf-8")
        planner = OpenAICompatiblePlanner(model="fixture", profile={"probe_schema": False})
        planner.project_instructions = read_instructions(self.root)
        answer = {"choices": [{"message": {"content": json.dumps(RESEARCH)}}]}
        with patch.object(planner, "_request", return_value=answer) as send:
            planner._structured("Use JSON", {"task": "inspect"}, {"type": "object"}, lambda x: None)
        messages = send.call_args.args[0]["messages"]
        data = json.loads(messages[1]["content"])
        self.assertIn("/Game/Art", data["project_conventions"])
        self.assertNotIn("fixture-key", data["project_conventions"])
        self.assertEqual(data["task"], "inspect")
        path.write_text("x" * 8193)
        agent = TaskAgent(self.world, Planner([RESEARCH, CREATE]))
        self.assertIn("8192", agent.run("create folder")["error"])
        self.assertFalse(self.world.documents)
        result = TaskAgent(self.world, Planner([RESEARCH, CREATE, FINISH]), project_instructions=False).run("create folder")
        self.assertTrue(result["success"], result)

    def test_json_report_redacts_provider_secret_from_question(self):
        output = io.StringIO()
        planner = Planner([{"status": "clarify", "reason": "Use private-fixture?", "commands": []}])
        planner.api_key = "private-fixture"
        with patch("unreal_harness.cli.inspect_project", return_value=(self.root, [])), \
                patch("unreal_harness.cli.OpenAICompatiblePlanner", return_value=planner), redirect_stdout(output):
            status = main(["ask", "create folder", "--project", str(self.root), "--json"],
                          transport_factory=lambda *a, **k: self.world)
        self.assertEqual(status, 3, output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["question"], "Use [REDACTED]?")

    def test_stream_is_ordered_and_finishes_with_reviewable_report(self):
        output = io.StringIO()
        planner = Planner([RESEARCH, CREATE])
        planner.api_key = "private-fixture"
        with patch("unreal_harness.cli.inspect_project", return_value=(self.root, [])), \
                patch("unreal_harness.cli.OpenAICompatiblePlanner", return_value=planner), redirect_stdout(output):
            status = main(["ask", "create folder", "--project", str(self.root), "--permissions", "plan", "--jsonl"],
                          transport_factory=lambda *a, **k: self.world)
        self.assertEqual(status, 3, output.getvalue())
        events = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(events[-1]["kind"], "task_result")
        self.assertEqual(events[-2]["kind"], "approval_requested")
        self.assertEqual([e["seq"] for e in events[:-1]], list(range(len(events)-1)))
        self.assertEqual({e["task_id"] for e in events[:-1]}, {events[-1]["report"]["task_id"]})
        self.assertNotIn("private-fixture", output.getvalue())
