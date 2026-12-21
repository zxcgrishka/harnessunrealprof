import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_memory import MemoryTests
from unreal_harness.memory.store import ProjectMemory
from unreal_harness.session.store import save_task, load_task
from unreal_harness.context import SessionCompactor


class IncrementalMemoryTests(unittest.TestCase):
    def test_cursor_does_not_rehydrate_archived_prefix(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = MemoryTests().state(root)
            state['status'] = 'running'
            state['events'] = [{'kind': 'note', 'data': 'x' * 10000}]
            cursor = {}
            save_task(root, state, cursor=cursor)
            with patch('unreal_harness.session.store.load_task', side_effect=AssertionError('prefix read')):
                for index in range(10):
                    state['events'].append({'kind': 'note', 'index': index})
                    save_task(root, state, cursor=cursor)
            self.assertEqual(load_task(root, state['task_id']), state)

    def test_indexed_writer_reads_no_historical_payloads_and_consolidates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state = MemoryTests().state(root)
            state['knowledge_scope'] = 'main:/Game/Map:revision1'
            state['events'] = [{'kind': 'project_instructions', 'source': 'AGENTS.md', 'sha256': 'abc'}]
            memory = ProjectMemory(root)
            memory.save(state, incremental=True)
            with patch.object(memory, '_hydrate', side_effect=AssertionError('archive read')):
                state['events'].append({'kind': 'dimension_plan_rejected', 'errors': ['wrong scale']})
                memory.save(state, incremental=True)
                self.assertEqual(memory.handoff(state['task_id'])['task_id'], state['task_id'])
                self.assertEqual(memory.recall('anything', task_id=state['task_id'])['summaries'][0]['task_id'], state['task_id'])
            knowledge = memory.knowledge(state['knowledge_scope'])
            self.assertEqual(len(knowledge), 2)
            self.assertEqual(memory.knowledge('main:/Game/Other:revision1'), [])
            self.assertTrue(all(k['source_task_id'] == state['task_id'] for k in knowledge))
            self.assertEqual(memory.load_checkpoint(state['task_id']), state)

    def test_compaction_retains_pending_approval_authority_and_goal(self):
        state = {'task_id': 'a' * 32, 'task': 'Build', 'criteria': [{'id': 'goal'}],
                 'authority': {'allowed_packages': ['/Game/A']}, 'active_plan': {'revision': 2},
                 'history': [{'phase': str(i)} for i in range(40)],
                 'events': [{'kind': 'unreal_request', 'document': {'run_id': 'unknown', 'commands': []}},
                            {'kind': 'approval_decision', 'batch_id': 'approved', 'approved': True}],
                 'report': {'remaining_checks': ['goal']}}
        original = copy.deepcopy(state)
        result = SessionCompactor().context(state, keep=4)
        self.assertEqual(len(result['history']), 4)
        protected = result['compaction']['protected']
        self.assertEqual(protected['pending_requests'], {'unknown': 0})
        self.assertEqual(protected['approvals'][0]['batch_id'], 'approved')
        self.assertEqual(protected['authority'], state['authority'])
        self.assertEqual(protected['criteria'], state['criteria'])
        self.assertEqual(state, original)
        self.assertEqual(SessionCompactor().context(state, keep=4, previous=result['compaction']), result)
