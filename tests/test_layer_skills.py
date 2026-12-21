"""Discovery remains lazy while activation validates fresh source files."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unreal_harness.skills import SkillRegistry


class SkillLayerTests(unittest.TestCase):
    def test_discovery_does_not_read_body_and_activation_uses_loader(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / 'Test.uproject').write_text('{}')
            path = root / '.agents/skills/check/SKILL.md'
            path.parent.mkdir(parents=True)
            path.write_text('---\nname: check\ndescription: Check resources\n---\nUse fresh evidence.', encoding='utf8')
            with patch('unreal_harness.skills.activation.load_instructions',
                       return_value=dict(name='check', instructions='fixture', sha256='digest')) as loader:
                registry = SkillRegistry(root)
                loader.assert_not_called()
                selected, _ = registry.resolve('$check', set())
                loader.assert_called_once()
                self.assertEqual(selected[0]['instructions'], 'fixture')
            path.write_text('---\nname: check\ndescription: Changed\n---\nNew body.', encoding='utf8')
            with self.assertRaisesRegex(ValueError, 'changed during discovery'):
                registry.resolve('$check', set())


if __name__ == '__main__':
    unittest.main()
