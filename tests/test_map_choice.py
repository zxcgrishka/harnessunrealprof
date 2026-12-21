import json
import unittest
from unittest.mock import patch

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.recipes import coverage_errors
from unreal_harness.unreal.planner import OpenAICompatiblePlanner


WORLD = '/Game/Example/Studio.Studio'
TASK = ('Используй найденный уровень под /Game. Если работоспособной карты под /Game нет, '
        'создай /Game/Maps/L_New; проверь освещение.')


def observation(action, **data):
    return {'phase': 'research', 'result': {'success': True, 'commands': [
        {'id': 'probe', 'action': action, 'success': True, 'data': data}]}}


HISTORY = [observation('project.inspect_state', world=WORLD),
           observation('asset.inspect', path=WORLD, exists_on_disk=True, **{'class': '/Script/Engine.World'})]
CRITERIA = [{'id': 'active', 'description': 'Active world',
             'command': {'id': 'state', 'action': 'project.inspect_state', 'arguments': {}},
             'path': '', 'operator': 'equals', 'value': {'world': WORLD, 'dirty_packages': [], 'complete': True}},
            {'id': 'disk', 'description': 'Saved world',
             'command': {'id': 'asset', 'action': 'asset.inspect', 'arguments': {'asset': WORLD}},
             'path': 'exists_on_disk', 'operator': 'equals', 'value': True}]


class MapChoiceTests(unittest.TestCase):
    def test_existing_world_covers_only_the_conditional_destination(self):
        for task in (TASK, 'If no working map exists, create /Game/Maps/L_New.'):
            self.assertEqual(coverage_errors(task, CRITERIA, HISTORY), [])
        for task in ('Создай /Game/Maps/L_New.', TASK + ' Также проверь /Game/Maps/L_New.',
                     TASK + ' Проверь BP_Other.', TASK.replace('под /Game нет', 'под /Game/Other нет')):
            self.assertTrue(coverage_errors(task, CRITERIA, HISTORY))

    def test_no_relaxation_on_unconfirmed_alternatives(self):
        for history in ([], HISTORY[:1], HISTORY[1:], [HISTORY[0], dict(HISTORY[1], phase='preflight')],
                        HISTORY + [observation('project.inspect_state', world='/Temp/Untitled')],
                        [HISTORY[0], observation('asset.inspect', path=WORLD, exists_on_disk=False,
                                                 **{'class': '/Script/Engine.World'})]):
            self.assertTrue(coverage_errors(TASK, CRITERIA, history))
        self.assertTrue(coverage_errors(TASK, CRITERIA[1:], HISTORY))

    def test_real_preparation_protocol_and_pinned_targets(self):
        planner = OpenAICompatiblePlanner(model='test', profile={'probe_schema': False})
        answer = {'status': 'ready', 'goal': TASK, 'criteria': CRITERIA}
        with patch.object(planner, '_request', return_value={'choices': [
                {'message': {'content': json.dumps(answer)}}]}) as request:
            result = planner.prepare_task(TASK, {'history': HISTORY, 'read_only': False,
                'action_catalog': describe_contract(['project.inspect_state', 'asset.inspect', 'project.save'])})
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(request.call_count, 1)
        pinned = json.loads(request.call_args.args[0]['messages'][1]['content'])['critical_state']
        self.assertNotIn('L_New', pinned['exact_targets'])
        self.assertEqual(pinned['map_choice']['world'], WORLD)

    def test_recovery_repair_reports_actual_length(self):
        planner = OpenAICompatiblePlanner(model='test', profile={'probe_schema': False})
        for strategy, key, limit in [('replan', 'approach', 600), ('help', 'help_query', 200)]:
            answers = [{'choices': [{'message': {'content': json.dumps(
                {'strategy': strategy, 'reason': 'retry', key: value})}}]} for value in ('a' * 922, 'level.inspect')]
            with patch.object(planner, '_request', side_effect=answers) as request:
                planner.recover_step(TASK, {'action_catalog': describe_contract(['level.inspect'])},
                                     {'category': 'schema_validation'})
            repair = request.call_args.args[0]['messages'][-1]['content']
            self.assertIn('922 characters', repair)
            self.assertIn('maximum ' + str(limit), repair)
