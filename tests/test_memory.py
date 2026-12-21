import copy
import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from unreal_harness.memory.store import ProjectMemory, MemoryStoreError, encoded
from unreal_harness.session.agent import TaskAgent
from unreal_harness.session.store import load_task, list_tasks, import_checkpoints
from unreal_harness.cli import main
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from test_task_agent import World, Planner, RESEARCH, CREATE, FINISH, CRITERIA


class MemoryTests(unittest.TestCase):
    def test_incremental_storage_and_final_checkpoint_compatibility(self):
        from unreal_harness.session.store import save_task
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory, state = ProjectMemory(root), self.state(root)
            state['status'] = 'running'
            state['events'] = [{'kind': 'note', 'value': 'x' * 4000}]
            path = save_task(root, state)
            journal = path.with_suffix('.jsonl')
            previous = journal.read_bytes()
            state['events'].append({'kind': 'note', 'value': 'next'})
            save_task(root, state)
            self.assertTrue(journal.read_bytes().startswith(previous))
            self.assertNotIn('events', json.loads(path.read_text(encoding="utf8")))
            self.assertEqual(load_task(root, state['task_id']), state)
            memory.save(state)
            with memory.connection() as db:
                checkpoint = json.loads(db.execute('SELECT checkpoint FROM tasks').fetchone()[0])
            self.assertNotIn('events', checkpoint)
            self.assertEqual(memory.load_checkpoint(state['task_id']), state)
            state['status'] = 'stopped'
            save_task(root, state)
            self.assertEqual(json.loads(path.read_text(encoding="utf8")), state)

    def test_lineage_and_explicit_scoped_knowledge_keep_evidence_addresses(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory, first = ProjectMemory(root), self.state(root)
            first['events'] = [{'kind': 'operator_decision', 'text': 'Use centimeters'}]
            memory.save(first)
            second = self.state(root, 'b' * 32)
            second['parent_task_id'] = first['task_id']
            memory.save(second)
            chain = memory.lineage_handoff(second['task_id'])
            self.assertEqual([t['task_id'] for t in chain['turns']], [second['task_id'], first['task_id']])
            memory.record_knowledge('units', 'Use centimeters', kind='convention', scope='main:Map',
                                    source_task_id=first['task_id'], source_seq=0)
            self.assertEqual(memory.knowledge('main:Map')[0]['source_seq'], 0)
            self.assertEqual(memory.knowledge('other:Map'), [])
            with self.assertRaises(ValueError):
                memory.record_knowledge('fake', 'unsupported', kind='convention', scope='main:Map',
                                        source_task_id=first['task_id'], source_seq=9)

    def test_handoff_rechecks_after_mutation_and_preserves_report_authority(self):
        from unreal_harness.memory.store import working_summary
        state = self.state(Path('.').resolve())
        state['criteria'] = copy.deepcopy(CRITERIA)
        state['history'] = [{'phase': 'acceptance', 'checks': [{'id': c['id'], 'success': True} for c in CRITERIA]},
                            {'document': {'commands': [{'id': 'edit', 'action': 'content.create_folder', 'arguments': {'path': '/Game/New'}}]}}]
        self.assertEqual(working_summary(state)['remaining_criteria'], [c['id'] for c in CRITERIA])
        state['report'] = {'remaining_checks': ['host_dimensions']}
        self.assertEqual(working_summary(state)['remaining_criteria'], ['host_dimensions'])

    def test_handoff_distinguishes_results_failures_pending_and_next_step(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory, state = ProjectMemory(root), self.state(root)
            state['events'] = self.event_pair()
            failed = self.event_pair(run_id='failed')
            failed[1]['result']['success'] = False
            failed[1]['result']['commands'][0].update(success=False, error='Asset unavailable')
            state['events'] += failed
            state['events'] += self.event_pair(run_id='unknown')[:1]
            state['report'] = {'error': 'Execution status unknown'}
            memory.save(state)
            handoff = memory.handoff(state['task_id'])
            self.assertEqual(handoff['done'][0]['seq'], 1)
            self.assertEqual(handoff['failed'][0]['error'], 'Asset unavailable')
            self.assertFalse(handoff['verified'])
            self.assertEqual(handoff['pending_requests'], ['unknown'])
            self.assertIn('Recover pending', handoff['next_step'])
            self.assertLessEqual(len(encoded(memory.handoff(state['task_id'], 512))), 512)

    def test_archive_reads_complete_large_log_in_bounded_lossless_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory, state = ProjectMemory(root), self.state(root)
            log = ('Привет\\\"\nошибка ' * 700) + 'конец'
            state['events'] = [{'kind': 'diagnostic_log', 'stderr': log}]
            memory.save(state)
            offset, chunks = 0, []
            while offset is not None:
                packet = memory.recall(state['task_id'], archive=True, event_seq=0, field='stderr', offset=offset, max_chars=700)
                self.assertLessEqual(len(encoded(packet)), 700)
                chunks.append(packet['chunk'])
                self.assertTrue(packet['next_offset'] is None or packet['next_offset'] > offset)
                offset = packet['next_offset']
            self.assertEqual(''.join(chunks), log)
            self.assertEqual(memory.stats()['events'], 1)

    def test_archive_search_all_kinds_and_pagination_has_no_gaps(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory, state = ProjectMemory(root), self.state(root)
            state['events'] = [{'kind': 'diagnostic_log', 'message': 'особая ошибка ' + str(i)} for i in range(17)]
            memory.save(state)
            before, seen = None, []
            while True:
                packet = memory.recall('особая ' + state['task_id'], archive=True, kind='diagnostic_log', before_seq=before, max_chars=800)
                seen.extend(e['seq'] for e in packet['archive'])
                if not packet['has_more']:
                    break
                before = packet['next_before_seq']
            self.assertEqual(seen, list(reversed(range(17))))
            missing = memory.recall(state['task_id'], archive=True, event_seq=0, field='unknown')
            self.assertTrue(missing['field_missing'])

    def test_real_provider_protocol_can_request_memory_without_native_tool_injection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            world = World(root)
            planner = OpenAICompatiblePlanner(profile={'fast_path': False, 'probe_schema': False}, model='fixture')
            recall = {'status': 'recall', 'reason': 'remember', 'memory_query': 'Target', 'memory_archive': True,
                      'memory_kind': 'unreal_response', 'memory_offset': 0, 'commands': []}
            preparation = {'status': 'ready', 'goal': 'create folder', 'criteria': CRITERIA}
            responses = [{'choices': [{'message': {'content': json.dumps(step)}}]} for step in
                         (RESEARCH, preparation, recall, CREATE, FINISH)]
            with patch.object(planner, '_request', side_effect=responses) as request:
                report = TaskAgent(world, planner).run('create /Game/Target')
            self.assertTrue(report['success'], report)
            action_prompt = json.loads(request.call_args_list[2].args[0]['messages'][1]['content'])
            self.assertIn('memory', action_prompt)
            self.assertIn('working_summary', action_prompt)
            checkpoint = load_task(root, report['task_id'])
            recalled = next(e for e in checkpoint['events'] if e['kind'] == 'memory_recall')
            self.assertIn('archive', recalled['result'])
            self.assertFalse(any(c['action'].startswith('memory') for document in world.documents for c in document['commands']))

    def test_archived_event_field_can_be_retrieved_after_fact_was_updated(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory, first = ProjectMemory(root), self.state(root)
            first['events'] = self.event_pair(data={'roughness': 0.2})
            memory.save(first)
            second = self.state(root, 'b' * 32)
            second['events'] = self.event_pair(data={'roughness': 0.8}, run_id='native-2')
            memory.save(second)
            result = memory.recall(first['task_id'], event_seq=1, field='result.commands.0.data.roughness', max_chars=6000)
            self.assertEqual(result['events'][0]['payload'], 0.2)
            self.assertEqual(memory.recall('M_Blue', field='roughness', max_chars=6000)['facts'][0]['data'], 0.8)
            self.assertEqual(memory.stats()['summaries'], 2)

    def test_invalid_reply_rolls_back_indexing_and_preserves_unknown_request(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory, state = ProjectMemory(root), self.state(root)
            pair = self.event_pair()
            state['events'] = pair[:1]
            memory.save(state)
            broken = copy.deepcopy(state)
            broken['events'].append(dict(pair[1], result={'success': True, 'commands': []}))
            with self.assertRaises(RuntimeError):
                memory.save(broken)
            self.assertEqual(memory.load_checkpoint(state['task_id']), state)
            self.assertEqual(memory.stats()['pending'], 1)
            self.assertEqual(memory.stats()['events'], 1)
            self.assertEqual(memory.stats()['facts'], 0)

    def test_importing_an_older_lineage_does_not_overwrite_newer_observations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory, old = ProjectMemory(root), self.state(root)
            old['events'] = self.event_pair(data={'roughness': 0.2})
            memory.save(old)
            latest = self.state(root, 'b' * 32)
            latest['events'] = self.event_pair(data={'roughness': 0.8}, run_id='new-native')
            memory.save(latest)
            resumed = self.state(root, 'c' * 32)
            resumed['events'] = copy.deepcopy(old['events'])
            memory.save(resumed)
            self.assertEqual(memory.recall('M_Blue', max_chars=6000)['facts'][0]['data']['roughness'], 0.8)

    def state(self, root, ident="a" * 32):
        return {"schema_version": 1, "project": str(root), "task_id": ident, "task": "Синий материал",
                "status": "stopped", "read_only": False, "verify": None, "criteria": [], "history": [], "events": [], "report": {}}

    def event_pair(self, action="material.inspect", args=None, data=None, run_id="native-1"):
        document = {"run_id": run_id, "commands": [{"id": "read", "action": action,
                      "arguments": args or {"material": "/Game/M_Blue"}}]}
        result = {"run_id": run_id, "success": True, "commands": [{"id": "read", "success": True,
                   "data": data or {"material": "/Game/M_Blue", "roughness": 0.2}}]}
        return [{"kind": "unreal_request", "document": document}, {"kind": "unreal_response", "request_id": run_id,
                "recorded_at": "2026-10-16T00:00:00+00:00", "result": result}]

    def test_agent_writes_sql_and_resume_works_without_json_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            world = World(root)
            stopped = TaskAgent(world, Planner([RESEARCH, CREATE]), max_steps=2).run("create /Game/Target")
            memory = ProjectMemory(root)
            self.assertEqual(memory.stats()["tasks"], 1)
            self.assertEqual(memory.load_checkpoint(stopped["task_id"])["criteria"], CRITERIA)
            Path(stopped["audit_path"]).unlink()
            self.assertEqual(load_task(root, stopped["task_id"])["task"], "create /Game/Target")
            resumed = TaskAgent(world, Planner([RESEARCH, FINISH])).resume(stopped["task_id"])
            self.assertTrue(resumed["success"], resumed)
            self.assertEqual(resumed["criteria"], CRITERIA)
            self.assertEqual(memory.stats()["tasks"], 2)
            self.assertEqual(len(list_tasks(root)), 2)

    def test_facts_only_come_from_native_reads_and_mutation_invalidates_them(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory, state = ProjectMemory(root), self.state(root)
            state["events"] = [{"kind": "model_response", "response": {"fake_fact": "M_Blue is red"}}] + self.event_pair()
            memory.save(state)
            fact = memory.recall("синий", max_chars=6000)["facts"][0]
            self.assertEqual(fact["data"]["roughness"], 0.2)
            self.assertTrue(fact["requires_reinspection"])
            self.assertEqual(fact["validity"], "observed")
            state["events"].append({"kind": "unreal_request", "document": {"run_id": "mutate-1", "commands": [
                {"id": "change", "action": "content.create_folder", "arguments": {"path": "/Game/Other"}}]}})
            memory.save(state)
            self.assertEqual(memory.recall(max_chars=6000)["facts"][0]["validity"], "historical")
            self.assertIn("mutate-1", memory.recall()["pending_requests"])
            # Saving a stopped checkpoint never confirms an unanswered native request.
            memory.save(state)
            self.assertEqual(memory.stats()["pending"], 1)

    def test_transaction_rejects_criteria_or_event_changes_without_partial_write(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory, state = ProjectMemory(root), self.state(root)
            state["criteria"] = copy.deepcopy(CRITERIA)
            state["events"] = self.event_pair()
            memory.save(state)
            bad = copy.deepcopy(state)
            bad["criteria"][0]["value"] = False
            with self.assertRaises(MemoryStoreError):
                memory.save(bad)
            bad = copy.deepcopy(state)
            bad["events"][0]["document"]["commands"][0]["arguments"] = {"material": "/Game/Wrong"}
            with self.assertRaises(MemoryStoreError):
                memory.save(bad)
            self.assertEqual(memory.load_checkpoint(state["task_id"]), state)

    def test_project_identity_and_corrupted_database_are_not_silently_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "first", root / "second"
            memory = ProjectMemory(first)
            memory.save(self.state(first))
            other = ProjectMemory(second)
            other.path.parent.mkdir(parents=True)
            shutil.copyfile(memory.path, other.path)
            with self.assertRaises(MemoryStoreError):
                other.stats()
            other.path.write_bytes(b"not sqlite")
            with self.assertRaises(MemoryStoreError):
                other.stats()

    def test_legacy_import_is_idempotent_and_does_not_modify_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = self.state(root)
            state["events"] = self.event_pair()
            checkpoint = root / "Saved/HarnessTasks" / (state["task_id"] + ".json")
            checkpoint.parent.mkdir(parents=True)
            checkpoint.write_text(json.dumps(state), encoding="utf-8")
            original = checkpoint.read_bytes()
            for _ in range(2):
                self.assertEqual(import_checkpoints(root)["imported"], 1)
            self.assertEqual(checkpoint.read_bytes(), original)
            self.assertEqual(ProjectMemory(root).stats()["events"], 2)
            self.assertEqual(ProjectMemory(root).stats()["facts"], 1)

    def test_recall_is_bounded_parameterized_and_reading_empty_memory_creates_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory = ProjectMemory(root)
            with redirect_stdout(io.StringIO()):
                self.assertEqual(main(["memory", "--project", str(root)]), 0)
            self.assertFalse(memory.path.exists())
            state = self.state(root)
            state["events"] = self.event_pair(data={"huge": "x" * 100000})
            memory.save(state)
            recalled = memory.recall("'; DROP TABLE tasks;--", max_chars=1200)
            self.assertLessEqual(len(encoded(recalled)), 1200)
            self.assertEqual(memory.stats()["tasks"], 1)

    def test_memory_failure_stops_before_any_native_request(self):
        with tempfile.TemporaryDirectory() as directory:
            world = World(Path(directory))
            with patch.object(ProjectMemory, "save", side_effect=MemoryStoreError("disk unavailable")):
                report = TaskAgent(world, Planner([RESEARCH])).run("inspect")
            self.assertFalse(report["success"])
            self.assertEqual(world.documents, [])

    def test_model_can_recall_memory_between_steps_without_executing_it_as_unreal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            memory = ProjectMemory(root)
            state = self.state(root)
            state["events"] = self.event_pair()
            memory.save(state)
            memory.finish_import()
            world = World(root)
            recall = {"status": "recall", "reason": "find prior material", "memory_query": "M_Blue", "commands": []}
            planner = Planner([RESEARCH, recall, CREATE, FINISH])
            report = TaskAgent(world, planner).run("create folder")
            self.assertTrue(report["success"], report)
            self.assertIn("memory", planner.contexts[0])
            self.assertTrue(any(event["kind"] == "memory_recall" for event in load_task(root, report["task_id"])["events"]))
            self.assertFalse(any(command["action"].startswith("memory") for doc in world.documents for command in doc["commands"]))
