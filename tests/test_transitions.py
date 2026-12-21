import copy
import unittest

from test_task_agent import World, RESEARCH, FINISH, CREATE, act, command, CRITERIA
from test_recovery import AdaptivePlanner
from unreal_harness.session.agent import TaskAgent
from unreal_harness.recovery.transitions import finish_transition


class TransitionTests(unittest.TestCase):
    def test_failed_read_then_replan_can_request_fixed_verification(self):
        class ReadFailure(World):
            def submit(self, doc, **kwargs):
                result = super().submit(doc, **kwargs)
                if not doc.get('dry_run'):
                    for cmd, reply in zip(doc['commands'], result['commands']):
                        if cmd['arguments'].get('path') == '/Game/Unknown':
                            result['success'] = reply['success'] = False
                            reply['error'] = 'No such inspection target'
                return result
        world = ReadFailure()
        world.folders.add('/Game/Target')
        planner = AdaptivePlanner([RESEARCH, act('content.list', {'path': '/Game/Unknown'}), FINISH],
                                  [dict(strategy='replan', reason='Wrong inspection target',
                                        approach='Run the original fixed check')])
        agent = TaskAgent(world, planner)
        result = agent.run('Check target folder')
        self.assertTrue(result['success'], result.get('error'))
        self.assertTrue(any(e['kind'] == 'verification_transition' for e in agent.events))
        self.assertEqual(len([d for d in world.documents if any(c['action'] == 'content.create_folder'
                                                               for c in d['commands'])]), 0)

    def test_failed_write_is_refreshed_but_never_treated_as_success(self):
        world = World()
        world.fail_next = True
        planner = AdaptivePlanner([RESEARCH, CREATE, FINISH],
                                  [dict(strategy='replan', reason='Inspect fixed goal', approach='Verify actual state')])
        agent = TaskAgent(world, planner, max_steps=3)
        result = agent.run('Create folder')
        self.assertFalse(result['success'])
        transition = next(e for e in agent.events if e['kind'] == 'verification_transition')
        self.assertEqual(transition['reads'], [CRITERIA[0]['command']])
        self.assertTrue(any(h['phase'] == 'recovery_inspect' for h in agent.history))
        self.assertFalse(next(e for e in agent.events if e['kind'] == 'verification')['checks'][0]['success'])

    def test_unknown_execution_blocks_even_when_no_change_was_reported(self):
        h = [dict(phase='action', document=dict(commands=CREATE['commands']),
                  result=dict(success=False, execution_status='unknown', commands=[]))]
        self.assertEqual(finish_transition(h, CRITERIA)['state'], 'blocked')

    def test_play_cannot_replace_reconciliation_of_a_failed_write(self):
        criteria = [dict(id='play', command=command('gameplay.verify_startup'))]
        history = [dict(document=dict(commands=CREATE['commands']), result=dict(success=False))]
        original = copy.deepcopy(history)
        self.assertEqual(finish_transition(history, criteria)['state'], 'blocked')
        self.assertEqual(history, original)
