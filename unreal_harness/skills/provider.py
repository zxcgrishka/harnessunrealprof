"""Attach selected skill references to the planner session."""
from ..diagnostics.observability import estimate_tokens

def activate_skills(planner, project, task, available, emit, *, enabled=True):
    extensions = dict(getattr(planner, 'context_extensions', None) or {})
    if 'skills' in extensions:
        extensions.pop('skills')
        planner.context_extensions = extensions
    if not project or not enabled or getattr(planner, 'disable_skills', False):
        return
    profile = getattr(planner, 'profile', None) or {}
    window = profile.get('context_budget', 16384)
    window = min(window, profile.get('server_context') or window)
    from .catalog import SkillRegistry
    registry = SkillRegistry(project)
    skills, skipped = registry.resolve(task, available, budget=min(8192, window // 8),
                                       secrets=(getattr(planner, 'api_key', None),))
    if skills:
        planner.context_extensions = dict(extensions, skills=skills)
    if skills or skipped:
        emit({'kind': 'skill_selection', 'active': [{'name': s['name'], 'sha256': s['sha256']} for s in skills],
              'skipped': skipped, 'estimated_tokens': estimate_tokens(skills) if skills else 0})
