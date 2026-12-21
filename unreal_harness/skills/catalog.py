"""Discover project-local declarative skills without executing files."""
from ..session.paths import project_root
from .loader import _metadata

class SkillRegistry:
    def __init__(self, project):
        self.root = project_root(project) / '.agents' / 'skills'
        self.skills = {}
        self.errors = {}
        if not self.root.is_dir():
            return
        if self.root.resolve() != self.root:
            raise ValueError('Skill directory must be inside the project without links')
        for path in sorted(self.root.glob('*/SKILL.md')):
            try:
                if path.resolve() != path or not path.is_file():
                    raise ValueError('linked or non-file skill')
                with path.open('rb') as stream:
                    skill = _metadata(stream, path)
                self.skills[skill.name] = skill
            except (OSError, ValueError) as exc:
                self.errors[path.parent.name] = str(exc)

    def resolve(self, task, available, *, budget=2048, secrets=()):
        from .activation import resolve
        return resolve(self, task, available, budget=budget, secrets=secrets)
