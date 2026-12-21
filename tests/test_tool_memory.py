import copy
import json
import unittest

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.guidance import tool_help
from unreal_harness.memory.tool_memory import restore_tool_memory, tool_memory_context


class ToolMemoryTests(unittest.TestCase):
    def setUp(self):
        self.catalog = describe_contract()
        self.name = 'level.create_primitive'
        self.help = tool_help(self.catalog, self.name)
        self.event = {'kind': 'tool_help', 'query': self.name, 'result': self.help}

    def test_roundtrip_stores_identity_and_restores_current_phase(self):
        memory = restore_tool_memory(None, self.catalog, events=[self.event])
        restored = tool_memory_context(json.loads(json.dumps(memory)), self.catalog, 'research')
        self.assertEqual(len(memory['contracts']), 1)
        self.assertEqual(set(memory['contracts'][0]), {'name', 'fingerprint'})
        self.assertFalse(restored['known_help'][self.name]['allowed_in_phase'])
        self.assertEqual(restored['learned_contracts'][0]['arguments_schema'], self.help['arguments_schema'])
        self.assertTrue(tool_memory_context(memory, self.catalog)['known_help'][self.name]['allowed_in_phase'])

    def test_changed_contract_and_removed_permission_invalidate_checkpoint(self):
        memory = restore_tool_memory(None, self.catalog, events=[self.event])
        changed = copy.deepcopy(self.catalog)
        next(m for m in changed if m['name'] == self.name)['arguments_schema']['required'].append('new_field')
        self.assertFalse(restore_tool_memory(memory, changed, events=[self.event])['contracts'])
        allowed = [m for m in self.catalog if m['name'] != self.name]
        self.assertEqual(tool_memory_context(memory, allowed), {'known_help': {}, 'learned_contracts': []})

    def test_history_help_is_preserved_but_reads_and_search_matches_are_not(self):
        history = [{'phase': 'tool_help', 'query': self.name, 'result': self.help}]
        memory = restore_tool_memory(None, self.catalog, history=history)
        self.assertEqual(memory['contracts'][0]['name'], self.name)
        events = [{'kind': 'model_request', 'selected_tools': [self.name]},
                  {'kind': 'tool_help', 'result': {'matches': [self.help]}},
                  {'kind': 'unreal_response', 'result': {'commands': [{'action': self.name}]}}]
        self.assertFalse(restore_tool_memory(None, self.catalog, events=events)['contracts'])

    def test_bounded_memory_keeps_most_recent_exact_contracts(self):
        names = ['asset.inspect', 'level.inspect', 'content.list', 'asset.inspect']
        events = [{'kind': 'tool_help', 'result': tool_help(self.catalog, name)} for name in names]
        memory = restore_tool_memory(None, self.catalog, events=events, limit=2)
        self.assertEqual([c['name'] for c in memory['contracts']], ['content.list', 'asset.inspect'])
        events[0]['result']['arguments_schema']['properties']['injected'] = {'type': 'string'}
        self.assertNotIn('injected', tool_memory_context(memory, self.catalog)['known_help']['asset.inspect']['arguments_schema']['properties'])

    def test_malformed_checkpoint_cannot_supply_a_contract(self):
        self.assertFalse(restore_tool_memory({'version': 2, 'contracts': [self.help]}, self.catalog)['contracts'])
        self.assertFalse(restore_tool_memory({'version': 1, 'contracts': None}, self.catalog)['contracts'])
        with self.assertRaises(ValueError):
            restore_tool_memory(None, self.catalog, limit=0)


if __name__ == '__main__':
    unittest.main()
