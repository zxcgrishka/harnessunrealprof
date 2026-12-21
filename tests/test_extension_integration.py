import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unreal_harness.session import interactive
from unreal_harness.diagnostics.evaluation import quality_metrics
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.skills import SkillRegistry, activate_skills
from unreal_harness.session.agent import TaskAgent
from unreal_harness.session.history import context_report
from test_task_agent import World, RESEARCH, CREATE, FINISH, CRITERIA


class ProjectExtensions(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.project = self.root / 'test.uproject'
        self.project.write_text('{"EngineAssociation":"5.8"}', encoding='utf8')

    def skill(self, name, fields='', body='Use exact labels.'):
        path = self.root / '.agents/skills' / name / 'SKILL.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'---\nname: {name}\ndescription: Example\n{fields}\n---\n{body}', encoding='utf8')
        return path

    def test_dependencies_filtered_by_policy_and_invocation(self):
        self.skill('read', 'tools: [level.inspect]')
        self.skill('build', 'dependencies:\n  - read\ntools: [level.create_primitive]\nkeywords: [башня, tower]')
        reg = SkillRegistry(self.project)
        allowed = {'level.inspect', 'level.create_primitive'}
        self.assertEqual([s['name'] for s in reg.resolve('Башня!', allowed)[0]], ['read', 'build'])
        self.assertEqual(reg.resolve('towers', allowed)[0], [])
        active, skipped = reg.resolve('tower', {'level.inspect'})
        self.assertFalse(active)
        self.assertIn('unavailable tools', skipped['build'])
        with self.assertRaisesRegex(ValueError, 'unavailable tools'):
            reg.resolve('$build', set())
        with self.assertRaisesRegex(ValueError, 'budget'):
            reg.resolve('$build', allowed, budget=5)

    def test_invalid_cycle_and_lazy_read(self):
        self.skill('alpha', 'dependencies: [beta]')
        self.skill('beta', 'dependencies: [alpha]')
        self.skill('bad', 'tools: broken')
        self.skill('long', body='a' * 17000)
        reg = SkillRegistry(self.root)
        self.assertIn('bad', reg.errors)
        self.assertEqual(reg.resolve('no match', set())[0], [])
        for name, reason in [('alpha', 'cyclic'), ('long', '16384'), ('absent', 'missing')]:
            with self.assertRaisesRegex(ValueError, reason):
                reg.resolve('$' + name, set())

    def test_secret_redaction_no_leak_between_tasks(self):
        self.skill('scene', body='Do not share SECRET_VALUE')
        planner = SimpleNamespace(api_key='SECRET_VALUE')
        events = []
        activate_skills(planner, self.root, '$scene', set(), events.append)
        self.assertNotIn('SECRET_VALUE', str(planner.context_extensions))
        activate_skills(planner, self.root, 'unrelated', set(), events.append)
        self.assertNotIn('skills', planner.context_extensions)
        activate_skills(planner, self.root, '$scene', set(), events.append, enabled=False)
        self.assertNotIn('skills', planner.context_extensions)

    def test_agent_sends_selected_skill_and_persists_diagnostics(self):
        self.skill('folders', 'keywords: [folder]\ntools: [content.create_folder]', 'Use project folders only.')
        planner = OpenAICompatiblePlanner(model='test', profile={'fast_path': False, 'probe_schema': False})
        steps = [RESEARCH, {'status': 'ready', 'goal': 'create folder', 'criteria': CRITERIA}, CREATE, FINISH]
        replies = [{'choices': [{'message': {'content': json.dumps(s)}}]} for s in steps]
        with patch.object(planner, '_request', side_effect=replies) as request:
            agent = TaskAgent(World(self.root), planner)
            result = agent.run('create folder /Game/Target')
        self.assertTrue(result['success'], result)
        self.assertIn('Use project folders only.', str(request.call_args_list))
        report = context_report(self.project, result['task_id'])
        self.assertIn('folders', report)
        self.assertIn('context_extensions', report)
        self.assertNotIn('Use project folders only.', report)

    def test_context_reports_hook_denial_before_first_snapshot(self):
        state = {'task_id': 'a' * 32, 'events': [
            {'kind': 'hook_result', 'event': 'session_start', 'name': 'limit', 'success': False,
             'output': {'reason': 'private payload'}}]}
        with patch('unreal_harness.session.history.load_task', return_value=state), \
                patch('unreal_harness.session.history.list_tasks', return_value=[state]):
            report = context_report(self.project)
        self.assertIn('session_start · limit', report)
        self.assertNotIn('private payload', report)

    def test_selected_hook_configuration_cannot_change_silently(self):
        from unreal_harness.hooks import Hooks, HookError
        path = self.root / 'hooks.json'
        path.write_text('{"version":1,"hooks":[]}', encoding='utf8')
        digest = Hooks.from_file(path).digest()
        path.write_text('{"version":1,"hooks":[{"event":"session_start","name":"new","command":["test"]}]}',
                        encoding='utf8')
        with self.assertRaises(HookError):
            Hooks.from_file(path, expected_digest=digest)

    def test_session_switches_and_hooks(self):
        self.skill('scene')
        hooks = self.root / 'test hooks.json'
        hooks.write_text('{"version":1,"hooks":[]}', encoding='utf8')
        prompts = ['/skills off', '/hooks "' + str(hooks) + '"', 'one', '/hooks off', '/skills on',
                   '/resume ' + 'a' * 32, '/hooks reset', 'three', '/exit']
        settings = {'project': str(self.project), 'model': 'test', 'auto_editor': False}
        output, calls = io.StringIO(), []
        with patch.object(interactive, 'load_settings', return_value=settings), \
                patch.object(interactive, 'prepare_project', return_value=True), \
                patch.object(interactive, 'list_models', return_value=['test']), \
                patch('builtins.input', side_effect=prompts), redirect_stdout(output):
            interactive.launch([], cli_main=lambda argv, **kw: calls.append(argv))
        self.assertIn('$scene', output.getvalue())
        self.assertIn('--no-skills', calls[0])
        self.assertIn(str(hooks), calls[0])
        self.assertIn('--no-hooks', calls[1])
        self.assertNotIn('--no-skills', calls[1])
        self.assertNotIn('--hooks', calls[2])
        self.assertNotIn('--no-hooks', calls[2])

    def test_false_success_excludes_pending_and_failed_setup(self):
        record = {'agent_result': {'success': True}, 'metrics': {}, 'elapsed_seconds': 1, 'success': False}
        metrics = quality_metrics([record, dict(record, success=True), dict(record, reopen={'status': 'pending'}),
                                   dict(record, agent_result=None, error='setup')])
        self.assertEqual(metrics['false_success_rate'], 0.5)
        self.assertEqual(metrics['graded'], 2)
        self.assertIsNone(quality_metrics([])['false_success_rate'])

    def test_declared_skill_references_have_provenance_and_cannot_escape(self):
        self.skill('scene', 'references: [references/units.md]')
        reference = self.root / '.agents/skills/scene/references/units.md'
        reference.parent.mkdir()
        reference.write_text('Units are centimeters.', encoding='utf8')
        registry = SkillRegistry(self.project)
        first = registry.resolve('$scene', set())[0][0]
        self.assertIn('Units are centimeters.', first['instructions'])
        reference.write_text('Use cm.', encoding='utf8')
        self.assertNotEqual(first['sha256'], registry.resolve('$scene', set())[0][0]['sha256'])
        self.skill('escape', 'references: [../outside.md]')
        self.assertIn('escape', SkillRegistry(self.project).errors)
