import json
import unittest
from unittest.mock import patch

from unreal_harness.planning.plan_scope import validate_plan_scope, permits_builtin_geometry
from unreal_harness.unreal.planner import OpenAICompatiblePlanner


class PlanScopeTests(unittest.TestCase):
    def test_explicit_engine_ban_is_distinct_from_new_asset_destinations(self):
        self.assertFalse(permits_builtin_geometry('Создай трассу. Не используй /Engine.'))
        self.assertFalse(permits_builtin_geometry('Use only assets in /Game.'))
        self.assertTrue(permits_builtin_geometry('Use existing primitives, create new assets only in /Game.'))
        self.assertTrue(permits_builtin_geometry('Используй кубы, новые ассеты сохраняй только в /Game.'))
        self.assertTrue(permits_builtin_geometry('Use standard primitives. Never edit /Engine.'))
        self.assertTrue(permits_builtin_geometry('Never use /Engine/Maps.'))

    def test_destination_does_not_limit_existing_sources(self):
        task = 'Create a track. All new assets go in /Game/Racing.'
        validate_plan_scope(task, [{'title': 'Create assets only in /Game/Racing. Reference /Engine primitives.'}])
        validate_plan_scope(task, [{'title': 'Создай новые ассеты только в /Game/Racing. Engine-карты не изменяй.'}])

    def test_generated_restrictions_require_user_instruction(self):
        titles = [
            'Используй новые или существующие ассеты только в /Game, обеспечь коллизию ограждений.',
            'Use existing assets exclusively in /Game.',
            'Never use /Engine assets.',
            'Не используй /Engine.',
            'You must copy primitive meshes into /Game first.',
        ]
        for title in titles:
            with self.subTest(title=title):
                with self.assertRaisesRegex(ValueError, 'source restrictions'):
                    validate_plan_scope('Create a racing game.', [{'title': title}])
                validate_plan_scope(title, [{'title': title}])

    def test_structured_repair_removes_invented_source_scope(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='test')
        replies = []
        for title in ('Use existing assets only in /Game to build the track.',
                      'Create track geometry under /Game/Racing using standard primitives.'):
            replies.append({'choices': [{'message': {'content': json.dumps({
                'tasks': [{'title': title, 'access': 'write'}]})}}]})
        with patch.object(planner, '_request', side_effect=replies) as request:
            tasks = planner.plan_tasks('Create a racing track.', {'read_only': False, 'single_outcome': False})
        self.assertEqual(request.call_count, 2)
        self.assertIn('standard primitives', tasks[0]['title'])


if __name__ == '__main__':
    unittest.main()
