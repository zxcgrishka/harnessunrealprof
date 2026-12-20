import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unreal_harness.action_contract import describe_contract, validate_document
from unreal_harness.guidance import GUIDE, enrich_catalog, tool_help, examples_for, execution_feedback
from unreal_harness.providers import OpenAICompatiblePlanner
from unreal_harness.task_agent import TaskAgent
from unreal_harness.task_store import load_task
from test_task_agent import World, Planner, RESEARCH, CREATE, FINISH, CRITERIA


def response(value):
    return {"choices": [{"message": {"content": json.dumps(value)}}]}


def help_step(query):
    return {"status": "help", "help_query": query, "reason": "Read the authoritative schema", "commands": []}


class GuidanceTests(unittest.TestCase):
    def test_empty_model_action_cannot_bypass_failed_host_acceptance(self):
        world, planner = World(), OpenAICompatiblePlanner(profile={'fast_path': False, 'probe_schema': False, 'automatic_discovery': False}, model='fixture', max_corrections=0)
        steps = [RESEARCH, {'status': 'ready', 'goal': 'create folder', 'criteria': CRITERIA},
                 {'status': 'act', 'reason': 'done', 'commands': []}]
        with patch.object(planner, '_request', side_effect=[response(s) for s in steps]):
            result = TaskAgent(world, planner, max_steps=2).run('create /Game/Target')
        self.assertFalse(result['success'])
        self.assertEqual(result['phase'], 'budget')
        self.assertNotIn('/Game/Target', world.folders)
        self.assertFalse(result['history'][-1]['checks'][0]['success'])

    def test_all_tools_have_descriptions_and_help_uses_canonical_schemas(self):
        catalog = describe_contract()
        original = copy.deepcopy(catalog)
        for meta in enrich_catalog(catalog):
            self.assertTrue(meta['description'])
            help_result = tool_help(catalog, meta['name'])
            self.assertEqual(help_result['arguments_schema'], meta['arguments_schema'])
            validate_document({'commands': [help_result['example']]})
        self.assertEqual(catalog, original)

    def test_examples_match_task_capability_and_phase(self):
        catalog = describe_contract()
        example = examples_for('синий материал металлик', catalog, 'action')[0]
        self.assertEqual(example['step']['commands'][0]['action'], 'material.create')
        self.assertTrue(example['hypothetical'])
        validate_document({'commands': example['step']['commands']})
        example = examples_for('материал', catalog, 'research')[0]
        self.assertEqual(example['step']['commands'][0]['action'], 'content.list')
        self.assertEqual(examples_for('материал', describe_contract(['content.list']), 'action'), [])
        repair = examples_for('материал', catalog, 'action', {'success': False})[0]
        self.assertEqual(repair['step']['commands'][0]['action'], 'content.list')
        self.assertIn('preserving', repair['when'])

    def test_memory_and_error_help_are_local_examples_not_execution(self):
        catalog = describe_contract(['content.list'])
        memory = tool_help(catalog, 'memory')
        self.assertEqual(memory['example']['status'], 'recall')
        self.assertEqual(memory['example']['commands'], [])
        self.assertTrue(memory['hypothetical'])
        error = tool_help(catalog, 'errors')
        self.assertIn('Do not repeat creation', error['next'])
        self.assertEqual(tool_help(catalog, 'workflow')['guide'], GUIDE)

    def test_real_provider_can_request_help_before_inspection_and_before_mutation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            world, planner = World(root), OpenAICompatiblePlanner(profile={'fast_path': False, 'probe_schema': False, 'automatic_discovery': False}, model='fixture')
            preparation = {'status': 'ready', 'goal': 'create folder', 'criteria': CRITERIA}
            steps = [help_step('content.list'), RESEARCH, preparation, help_step('content.create_folder'), CREATE, FINISH]
            with patch.object(planner, '_request', side_effect=[response(s) for s in steps]) as request:
                result = TaskAgent(world, planner).run('create folder /Game/Target')
            self.assertTrue(result['success'], result)
            self.assertEqual(result['steps'], 5)
            self.assertEqual(len(world.documents), 6)
            contexts = [json.loads(call.args[0]['messages'][1]['content']) for call in request.call_args_list]
            self.assertEqual(contexts[1]['tool_help']['name'], 'content.list')
            self.assertEqual(contexts[4]['tool_help']['name'], 'content.create_folder')
            self.assertEqual(contexts[4]['criteria'], CRITERIA)
            self.assertTrue(all(GUIDE in call.args[0]['messages'][0]['content'] for call in request.call_args_list))
            events = load_task(root, result['task_id'])['events']
            self.assertEqual(len([e for e in events if e['kind'] == 'tool_help']), 2)

    def test_discovery_cannot_escape_step_budget_or_execute_embedded_commands(self):
        world = World()
        # The final paid lookup is usable. A further lookup is blocked.
        result = TaskAgent(world, Planner([help_step('content.list'), RESEARCH, help_step('content.create_folder'),
                                          help_step('workflow')]), max_steps=2).run('inspect')
        self.assertEqual(result['discovery_steps'], 2)
        self.assertEqual(result['phase'], 'budget')
        self.assertEqual(len(world.documents), 3)
        self.assertFalse(any(c['action'] == 'content.create_folder' for d in world.documents for c in d['commands']))
        bad_help = dict(help_step('content.create_folder'), commands=CREATE['commands'])
        for steps in ([bad_help], [RESEARCH, bad_help]):
            world = World()
            result = TaskAgent(world, Planner(steps)).run('create folder')
            self.assertFalse(result['success'])
            self.assertNotIn('/Game/Target', world.folders)

    def test_deferred_action_is_loaded_by_help_even_when_router_omits_it(self):
        planner = OpenAICompatiblePlanner(profile={'fast_path': False, 'probe_schema': False}, model='fixture')
        context = {'action_catalog': describe_contract(), 'phase': 'action', 'criteria': [], 'history': [],
                   'steps_remaining': 4, 'read_only': False}
        with patch.object(planner, '_select_actions', return_value={'content.list'}), patch.object(planner, '_request', return_value=response(help_step('material.create'))):
            step = planner.next_step('create material', context)
        context['tool_help'] = tool_help(context['action_catalog'], step['help_query'])
        create = examples_for('material', context['action_catalog'], 'action')[0]['step']
        with patch.object(planner, '_select_actions', return_value={'content.list'}), patch.object(planner, '_request', return_value=response(create)) as request:
            result = planner.next_step('create material', context)
        self.assertEqual(result, create)
        sent = json.loads(request.call_args.args[0]['messages'][1]['content'])
        self.assertIn('material.create', [m['name'] for m in sent['catalog']])
        self.assertIn('blueprint.create', sent['tool_directory']['blueprint'])
        self.assertNotIn('arguments_schema', sent['tool_help'])

    def test_help_is_filtered_by_runtime_capability_and_explains_phase_limits(self):
        catalog = describe_contract(['content.list', 'content.create_folder'])
        self.assertFalse(tool_help(catalog, 'content.create_folder', 'reconcile')['allowed_in_phase'])
        help_result = tool_help(describe_contract(['content.list']), 'content.create_folder')
        self.assertEqual(help_result['matches'], [])
        self.assertNotIn('content.create_folder', json.dumps(help_result['directory']))
        for query in ('', ' ' * 4, 'x' * 201, None):
            with self.assertRaises(ValueError):
                tool_help(catalog, query)

    def test_partial_failure_feedback_survives_help_and_preserves_acceptance(self):
        result = {'success': False, 'commands': [{'id': 'ok', 'success': True}, {'id': 'bad', 'success': False, 'error': 'Wrong type'}]}
        history = [{'phase': 'action', 'result': result}, {'phase': 'tool_help', 'result': {'name': 'object.set'}}]
        feedback = execution_feedback(history, result)
        self.assertEqual(feedback['commands'][0]['success'], True)
        self.assertEqual(feedback['commands'][1]['error'], 'Wrong type')
        self.assertIn('preserve', feedback['next'])
        history.append({'phase': 'acceptance', 'checks': [{'id': 'blue', 'success': False}]})
        self.assertEqual(execution_feedback(history, result)['failed_criteria'], ['blue'])

    def test_compaction_retains_manual_and_loaded_tool_schema(self):
        planner = OpenAICompatiblePlanner(profile={'fast_path': False, 'probe_schema': False}, model='fixture')
        context = {'action_catalog': describe_contract(['content.list']), 'phase': 'research', 'criteria': [],
                   'history': [], 'steps_remaining': 3, 'read_only': True, 'tool_help': tool_help(describe_contract(), 'content.list')}
        partial = {'choices': [{'message': {'content': '{'}, 'finish_reason': 'length'}]}
        with patch.object(planner, '_request', side_effect=[partial, response(RESEARCH)]) as request:
            planner.next_step('inspect folder', context)
        payload = request.call_args.args[0]
        self.assertIn(GUIDE, payload['messages'][0]['content'])
        context = json.loads(payload['messages'][1]['content'])
        self.assertIn('arguments_schema', context['catalog'][0])
        self.assertEqual(context['tool_help']['name'], 'content.list')
        self.assertNotIn('examples', context)
