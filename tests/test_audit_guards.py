import copy
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_task_agent import World, Planner, CREATE, RESEARCH, FINISH, CRITERIA
from test_requirements import execution, PATH
from unreal_harness.execution.single_pass import AgentRun
from unreal_harness.session.agent import TaskAgent
from unreal_harness.unreal.contracts.identity import completed_mutations, command_key
from unreal_harness.unreal.planner import connection_settings, OpenAICompatiblePlanner, ProviderError
from unreal_harness.policy import infer_read_only
from unreal_harness.verification.requirements import guard_writes, persistence_errors
from unreal_harness.planning.work_plan import allow_batch, publish, record_checks


class AuditGuards(unittest.TestCase):
    def test_scope_of_environment_key(self):
        with patch.dict(os.environ, {"UNREAL_HARNESS_LLM_ENDPOINT": "https://trusted.invalid/v1",
                                    "UNREAL_HARNESS_LLM_API_KEY": "local-test"}):
            self.assertIn("Authorization", connection_settings()[1])
            self.assertNotIn("Authorization", connection_settings("https://other.invalid/v1")[1])
            self.assertFalse(OpenAICompatiblePlanner(endpoint="https://other.invalid/v1", model="test").api_key)
            with self.assertRaises(ProviderError):
                connection_settings("http://other.invalid/v1", "explicit")

    def test_mixed_actions_preserve_explicit_read_only(self):
        for verb in ("spawn", "compile", "place", "duplicate"):
            self.assertFalse(infer_read_only("Inspect and " + verb + " a cube"))
            self.assertTrue(infer_read_only("Read only, " + verb + " a cube"))

    def test_no_save_is_a_precondition(self):
        for action in ("blueprint.create", "blueprint.edit", "material.create",
                       "material_instance.create", "material_instance.set_parameters"):
            with self.assertRaises(ValueError):
                guard_writes("Не сохраняй", [{"action": action}])
            guard_writes("Do not save", [{"action": action, "arguments": {"save": False}}])
        with self.assertRaises(ValueError):
            guard_writes("Do not save", [{"action": "project.save", "arguments": {}}])

    def test_persistence_for_existing_package_and_map(self):
        history = [execution("blueprint.edit", {"blueprint": PATH}, {"saved": False}),
                   execution("level.spawn_actor", {}, {"actor_name": "Test"})]
        self.assertEqual(len(persistence_errors("Save changes", history)), 2)
        history.append(execution("project.save", {"save_assets": True, "save_level": True, "asset_paths": [PATH]},
                                 {"assets_saved": True, "asset_paths": [PATH], "level_saved": True}))
        self.assertFalse(persistence_errors("Save changes", history))
        history.append(execution("level.set_actor_transform", {}, {}))
        self.assertEqual(len(persistence_errors("Save changes", history)), 1)

    def test_actor_identity_bound_before_approval(self):
        args = {"actor_label": "Cube"}
        command = {"action": "level.set_actor_property", "arguments": args}
        history = [execution("level.inspect", {}, {"actors": [{"label": "Cube", "path": "/Game/M.M:PersistentLevel.A"}]})]
        history[0]["result"]["commands"][0]["action"] = "level.inspect"
        guard_writes("change", [command], history)
        self.assertEqual(args["expected_world"], "/Game/M.M")
        args["actor_path"] = "/Game/N.N:PersistentLevel.A"
        with self.assertRaises(ValueError):
            guard_writes("change", [command], history)

    def test_single_pass_manual_read_cannot_mask_failed_write(self):
        class WrongWorld(World):
            def submit(self, document, **kwargs):
                response = super().submit(document, **kwargs)
                self.folders = {"/Game"}
                return response
        agent = AgentRun(WrongWorld(), lambda *_: {"commands": CREATE["commands"]})
        result = agent.run("create /Game/Target", verify={"commands": RESEARCH["commands"]})
        self.assertEqual(result["phase"], "verify", result)
        self.assertFalse(result["success"])
        self.assertEqual(len(result["verification"]["commands"]), 2)

    def test_clarification_replaces_old_target(self):
        with tempfile.TemporaryDirectory() as folder:
            world = World(Path(folder))
            question = {"status": "clarify", "commands": [], "reason": "Which folder?"}
            first = TaskAgent(world, Planner([RESEARCH, question])).run("create a folder")
            criteria, create = copy.deepcopy(CRITERIA), copy.deepcopy(CREATE)
            criteria[0]["command"]["arguments"]["path"] = "/Game/Other"
            create["commands"][0]["arguments"]["path"] = "/Game/Other"
            planner = Planner([RESEARCH, create, FINISH], criteria)
            agent = TaskAgent(world, planner)
            report = agent.resume(first["task_id"], answer="/Game/Other")
            self.assertTrue(report["success"], report)
            self.assertEqual(report["criteria"], criteria)
            self.assertTrue(any(e["kind"] == "criteria_superseded" for e in agent.events))

    def test_replay_distinguishes_skips_and_new_revisions(self):
        events = []
        save = {"id": "save", "action": "project.save", "arguments": {}}
        for index, (cmd, skipped) in enumerate([(save, True), (save, False), (CREATE["commands"][0], False)]):
            events.extend([{"kind": "unreal_request", "document": {"run_id": index, "commands": [cmd]}},
                           {"kind": "unreal_response", "request_id": index, "result": {"commands": [
                               {"id": cmd["id"], "success": True, "skipped": skipped}]}}])
            self.assertEqual(command_key(save) in completed_mutations(events), index == 1)

    def test_plan_cannot_skip_predecessor(self):
        criteria = [{"id": "a"}, {"id": "b"}]
        milestones = [{"title": "Inspect", "checks": ["a"], "writes": []},
                      {"title": "Create", "checks": ["b"], "writes": ["content.create_folder"]}]
        plan = publish(criteria, {"content.create_folder"}, reason="test", milestones=milestones)
        with self.assertRaises(ValueError):
            allow_batch(plan, CREATE["commands"])
        updated = record_checks(plan, [{"id": "a", "success": True}], 12)
        allow_batch(updated, CREATE["commands"])
        self.assertEqual(updated["items"][0]["evidence"], [12])
        with self.assertRaises(ValueError):
            publish(criteria, set(), reason="invalid", milestones=milestones[:1])

    def test_stream_handles_fragmented_utf8_and_requires_complete_response(self):
        import json
        from unreal_harness.providers.response import ChatStream, ResponseError, final_object
        def event(content, finish=None, ident='id'):
            packet = {"id": ident, "choices": [{"delta": {"content": content}, "finish_reason": finish}]}
            return ('data: ' + json.dumps(packet, ensure_ascii=False) + '\r\n\r\n').encode()
        stream = ChatStream()
        for byte in event('{"answer":') + event('"да"}', 'stop'):
            stream.feed(bytes([byte]))
        with self.assertRaises(ResponseError):
            stream.result()
        self.assertTrue(stream.feed(b'data: [DONE]\n\n'))
        self.assertEqual(final_object(stream.result()), {'answer': 'да'})
        mixed = ChatStream()
        mixed.feed(event('{'))
        with self.assertRaises(ResponseError):
            mixed.feed(event('}', 'stop', 'other'))

    def test_stream_pause_stops_before_next_chunk(self):
        from io import BytesIO
        from unreal_harness.session.control import OperatorPause
        planner = OpenAICompatiblePlanner(model='test', profile={'stream': True, 'probe_schema': False})
        planner.check_pause = unittest.mock.Mock(side_effect=[None, OperatorPause()])
        with patch('unreal_harness.providers.transport.urlopen', return_value=BytesIO(b': ping\n\n')):
            with self.assertRaises(OperatorPause):
                planner._request({'stream': True}, {})

    def test_plan_revision_is_in_approval_signature(self):
        from unreal_harness.security.permissions import ApprovalStop, approve_once, review_batch
        plan = publish(CRITERIA, {'content.create_folder'}, reason='test')
        with self.assertRaises(ApprovalStop) as stop:
            review_batch(CREATE, CRITERIA, 'plan', None, lambda e: None, plan=plan)
        proposal = stop.exception.proposal
        state = {'report': {'phase': 'approval_required', 'proposal': proposal}, 'active_plan': plan}
        plan['revision'] += 1
        with self.assertRaisesRegex(ValueError, 'Plan changed'):
            approve_once(state, proposal['batch_id'])

    def test_plan_update_and_evidence_reach_model_and_archive(self):
        update = {'status': 'update_plan', 'commands': [], 'reason': 'Separate phases',
                  'milestones': [{'title': 'Create', 'checks': ['folder'], 'writes': ['content.create_folder']}]}
        planner = Planner([RESEARCH, update, CREATE, FINISH])
        agent = TaskAgent(World(), planner)
        self.assertTrue(agent.run('create folder')['success'])
        self.assertEqual(planner.contexts[-1]['active_plan']['revision'], 2)
        item = agent.active_plan['items'][0]
        self.assertEqual(item['status'], 'verified')
        self.assertEqual(agent.events[item['evidence'][0]]['kind'], 'plan_progress')

    def test_content_folder_is_not_an_asset_package(self):
        from unreal_harness.verification.requirements import persistence_probes
        folder = execution("content.create_folder", {"path": "/Game/Demo"}, {"path": "/Game/Demo"},
                           changed_objects=["/Game/Demo"])
        self.assertEqual(persistence_probes("Create folder and save", [folder]), [])
        self.assertEqual(persistence_errors("Create folder and save", [folder]), [])

    def test_new_checks_never_replace_the_original_criteria(self):
        extra = copy.deepcopy(CRITERIA[0])
        extra["id"] = "parent"
        extra["command"]["arguments"]["path"] = "/Game"
        update = {"status": "update_plan", "commands": [], "reason": "also check parent",
                  "milestones": [{"title": "Verify", "checks": ["folder", "parent"], "writes": []}],
                  "additional_criteria": [extra]}
        agent = TaskAgent(World(), Planner([RESEARCH, update, FINISH]), max_steps=3)
        result = agent.run("create folder")
        self.assertFalse(result["success"])
        self.assertEqual([c["success"] for c in result["latest_acceptance"]], [False, True])
