import ast
import math
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import Mock

from unreal_harness.session.agent import TaskAgent
from unreal_harness.unreal.contracts.action_contract import validate_document


class MultiviewTests(unittest.TestCase):
    def test_second_camera_is_perpendicular_and_higher_around_same_target(self):
        path = Path(__file__).resolve().parents[1] / 'templates/unreal-project/Content/Python/execute_actions.py'
        node = next(n for n in ast.parse(path.read_text(encoding='utf8')).body
                    if isinstance(n, ast.FunctionDef) and n.name == 'capture_camera_position')
        ns = {'math': math}
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<camera>', 'exec'), ns)
        center = [300, -800, 70]
        a = ns['capture_camera_position'](center, [100, 300, 30], .71, 0)
        b = ns['capture_camera_position'](center, [100, 300, 30], .71, 1)
        self.assertAlmostEqual(sum((a[i]-center[i])*(b[i]-center[i]) for i in (0, 1)), 0)
        self.assertGreater(b[2], a[2])
        self.assertAlmostEqual(math.dist(a, center), math.dist(b, center))

    def test_uncertain_retry_needs_consent_budget_and_distinct_native_capture(self):
        for consent, reserve, forged, expected in [(True, 5, False, 2), (False, 5, False, 0),
                                                  (True, 20, False, 1), (True, 5, True, 1)]:
            with self.subTest(consent=consent, reserve=reserve, forged=forged), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                paths = ['/Game/Test.Map:PersistentLevel.Panel']
                first = {'image_path': str(root/'Saved/HarnessAudit/viewport_first.png'), 'actor_paths': paths,
                         'camera_location': [1, 2, 3], 'view': 0}
                second = dict(first, image_path=str(root/'Saved/HarnessAudit/viewport_second.png'), view=1,
                              camera_location=[3, 2, 7] if not forged else [1, 2, 3])
                review = Mock(side_effect=[{'verdict': 'uncertain', 'reason': 'Obscured'},
                                           {'verdict': 'matches', 'reason': 'Visible'}])
                planner = types.SimpleNamespace(endpoint='https://provider.test/v1',
                    profile={'image_sharing': consent, 'image_input': True}, review_viewport_capture=review)
                submit = Mock(return_value={'success': True, 'run_id': 'second', 'viewport_capture': second})
                agent = types.SimpleNamespace(planner=planner, prompt_plan=None, scene_program=None,
                    transport=types.SimpleNamespace(project_root=root), _event=Mock(), _submit=submit,
                    criteria=[], scene_reserve=reserve, command_count=2, max_commands=15,
                    available_actions={'level.inspect'}, _remaining=lambda: 60)
                TaskAgent._review_capture(agent, 'Check appearance', {'run_id': 'first', 'viewport_capture': first},
                                         [{'action': 'level.create_primitive'}], milestone=True)
                self.assertEqual(review.call_count, expected)
                if submit.called:
                    doc = submit.call_args.args[0]
                    validate_document(doc)
                    self.assertEqual(doc['viewport_capture']['actor_paths'], paths)
                    self.assertEqual(submit.call_args.args[1], 'visual_inspect')
