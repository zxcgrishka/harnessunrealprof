"""Select skills within tool and context budgets, then activate references."""
import re
from ..observability import estimate_tokens
from .loader import load_instructions
from .types import NAME

def resolve(registry, task, available, *, budget=2048, secrets=()):
    explicit = set(re.findall(r'(?<!\w)\$(' + NAME + r')(?![\w-])', task))
    selected, skipped = {}, dict(registry.errors)
    text = task.casefold()
    matches = {s.name: sum(bool(re.search(r'(?<!\w)' + re.escape(k.casefold()) + r'(?!\w)', text))
                           for k in s.keywords) for s in registry.skills.values()}
    # For manifests without triggers require two shared descriptive terms.
    words = set(re.findall(r'\w{5,}', text))
    for skill in registry.skills.values():
        if not skill.keywords:
            terms = words.intersection(re.findall(r'\w{5,}', skill.description.casefold()))
            if len(terms) >= 2:
                matches[skill.name] = len(terms)
    roots = sorted(explicit | {n for n in matches if matches[n]},
                   key=lambda n: (n not in explicit, -matches.get(n, 0), n))
    for name in roots:
        pending = {}

        def include(key, ancestors=()):
            if key in selected or key in pending:
                return
            if key in ancestors:
                raise ValueError('cyclic skill dependency: ' + ' -> '.join((*ancestors, key)))
            skill = registry.skills.get(key)
            if not skill:
                raise ValueError('missing or invalid skill: ' + key)
            missing = set(skill.tools) - set(available)
            if missing:
                raise ValueError('unavailable tools: ' + ', '.join(sorted(missing)))
            if len(ancestors) >= 8 or len(pending) >= 16:
                raise ValueError('skill dependency limit exceeded')
            for dep in skill.dependencies:
                include(dep, (*ancestors, key))
            pending[key] = load_instructions(skill, secrets)

        try:
            include(name)
            if estimate_tokens([*selected.values(), *pending.values()]) > budget:
                raise ValueError('skill token budget exceeded')
            selected.update(pending)
        except (ValueError, OSError) as exc:
            if name in explicit:
                raise ValueError(f'Skill {name}: {exc}') from exc
            skipped[name] = str(exc)
    return list(selected.values()), skipped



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
