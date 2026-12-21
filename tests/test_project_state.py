import copy
import unittest

from unreal_harness.unreal.state import project_state, summary
from unreal_harness.planning.dependency_plan import build_plan, next_objective


def criterion(ident, action='asset.inspect', target='/Game/BP_Sensor'):
    field = 'blueprint' if action == 'blueprint.inspect' else 'asset'
    return dict(id=ident, description=ident, command=dict(id=ident, action=action, arguments={field: target}),
                path='exists', operator='equals', value=True)


def read(c, exists=True):
    cmd = c['command']
    return dict(phase='action', document=dict(commands=[cmd]), result=dict(success=True, commands=[
        dict(id=cmd['id'], action=cmd['action'], success=True, data=dict(exists=exists))]))


class ProjectStateTests(unittest.TestCase):
    def test_comparison_requires_both_observations_without_ordering_cycle(self):
        a, b = criterion('asset'), criterion('blueprint', 'blueprint.inspect')
        a.pop('value')
        a['compare_to'] = dict(criterion_id='blueprint', path='exists')
        self.assertFalse(build_plan([a, b], project_state([read(a)]))['observed_matches'])
        self.assertEqual(build_plan([a, b], project_state([read(a), read(b)]))['observed_matches'],
                         ['asset', 'blueprint'])

    def test_play_does_not_unlock_unchanged_checkpoint(self):
        play = criterion('play', 'gameplay.verify_startup')
        self.assertEqual(project_state([read(play)])['edit_epoch'], 0)

    def test_known_local_change_only_invalidates_affected_asset_and_dependents(self):
        a = criterion('a', target='/Game/A')
        b = criterion('b', target='/Game/B')
        c = criterion('c', target='/Game/C')
        record = read(c)
        record['result']['commands'][0]['data']['reference'] = '/Game/A.A'
        cmd = dict(id='edit', action='blueprint.edit', arguments=dict(blueprint='/Game/A'))
        write = dict(document=dict(commands=[cmd]), result=dict(success=True, commands=[
            dict(id='edit', action=cmd['action'], success=True, changed_objects=['/Game/A.A'])]))
        state = project_state([read(a), read(b), record, write])
        self.assertEqual(build_plan([a, b, c], state)['observed_matches'], ['b'])

    def test_write_and_new_attempt_require_refresh_but_preserve_structure(self):
        a = criterion('asset')
        h = [read(a)]
        self.assertEqual(build_plan([a], project_state(h))['observed_matches'], ['asset'])
        write = dict(id='edit', action='blueprint.edit', arguments=dict(blueprint='/Game/BP_Sensor'))
        h.append(dict(document=dict(commands=[write]), result=dict(success=False, commands=[])))
        state = project_state(h)
        plan = build_plan([a], state)
        self.assertEqual(plan['delta'][0]['status'], 'stale')
        self.assertEqual(plan['delta'][0]['refresh_command'], a['command'])
        self.assertIn('/Game/BP_Sensor', state['assets'])
        h.append(read(a))
        self.assertEqual(build_plan([a], project_state(h, attempt_start=3))['delta'][0]['status'], 'stale')
        self.assertEqual(build_plan([a], project_state(h, attempt_start=2))['observed_matches'], ['asset'])

    def test_dag_routes_behavior_after_fresh_technical_checks(self):
        a, b = criterion('asset'), criterion('blueprint', 'blueprint.inspect')
        play = criterion('behavior', 'gameplay.verify_startup')
        cs = [play, b, a]
        plan = build_plan(cs, project_state([]))
        self.assertEqual(next_objective(plan)['id'], 'asset')
        plan = build_plan(cs, project_state([read(a), read(b)]))
        self.assertEqual(plan['ready'], ['behavior'])
        self.assertEqual(next_objective(plan)['intent'], 'implement_behavior')
        self.assertNotIn('refresh_command', plan['delta'][-1])
        self.assertEqual(plan['delta'][-1]['status'], 'unknown')
        with self.assertRaisesRegex(ValueError, 'cycle'):
            build_plan([a, b], project_state([]), {'asset': ['blueprint']})
        with self.assertRaisesRegex(ValueError, 'Unknown'):
            build_plan([a], project_state([]), {'asset': ['missing']})

    def test_replay_is_pure_bounded_and_failed_reads_do_not_certify(self):
        c = criterion('asset')
        h = [read(c) for _ in range(250)]
        original = copy.deepcopy(h)
        state = project_state(h)
        self.assertEqual(len(state['observations']), 1)
        self.assertEqual(project_state(h), state)
        self.assertNotIn('data', summary(state)['observations'][0])
        h.append(dict(document=dict(commands=[c['command']]), result=dict(success=False, commands=[])))
        self.assertFalse(build_plan([c], project_state(h))['observed_matches'])
        self.assertEqual(original, h[:-1])

    def test_dependency_identities_and_preflight_never_become_evidence(self):
        c = criterion('asset')
        record = read(c)
        record['result']['commands'][0]['data']['component'] = dict(mesh='/Game/Mesh.Mesh')
        state = project_state([record])
        self.assertEqual(state['dependencies'], [dict(source='/Game/BP_Sensor', target='/Game/Mesh')])
        record['document']['dry_run'] = True
        self.assertFalse(project_state([record])['observations'])
