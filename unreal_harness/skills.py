"""Discover bounded, declarative Unreal project skills. No script execution."""
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re

from .observability import estimate_tokens, redact
from .task_store import project_root


NAME = r'[a-z][a-z0-9_-]{0,63}'
LISTS = {'tools', 'dependencies', 'keywords', 'references'}


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: Path
    keywords: tuple
    tools: tuple
    dependencies: tuple
    references: tuple = ()


def _header(stream):
    """Small front matter subset: text fields and plain YAML lists."""
    fields = {}
    key = None
    if stream.readline(8).strip() != b'---':
        raise ValueError('missing front matter')
    while stream.tell() < 4096:
        raw = stream.readline(4097)
        if not raw or stream.tell() > 4096:
            break
        line = raw.decode('utf-8').strip()
        if line == '---':
            return fields
        if not line or line.startswith('#'):
            continue
        if line.startswith('- ') and key in LISTS:
            fields[key].append(line[2:].strip().strip('"\''))
            continue
        key, sep, value = line.partition(':')
        if not sep or key in fields or key not in LISTS | {'name', 'description'}:
            raise ValueError('invalid or duplicate skill field: ' + key)
        value = value.strip()
        if key in LISTS:
            if value and not (value.startswith('[') and value.endswith(']')):
                raise ValueError('expected a list for ' + key)
            fields[key] = [v.strip().strip('"\'') for v in value[1:-1].split(',') if v.strip()]
        else:
            fields[key] = value.strip('"\'')
    raise ValueError('missing closing --- or front matter exceeds 4096 bytes')


def _metadata(stream, path):
    data = _header(stream)
    name = data.get('name', '')
    if not re.fullmatch(NAME, name) or name != path.parent.name or not data.get('description'):
        raise ValueError('name must match the directory and description is required')
    for key in LISTS:
        items = data.get(key, [])
        if len(items) > 32 or any(not s or len(s) > 128 for s in items):
            raise ValueError('invalid ' + key)
    if any(not re.fullmatch(NAME, dep) for dep in data.get('dependencies', [])):
        raise ValueError('invalid dependency name')
    if any(not re.fullmatch(r'references/[A-Za-z0-9_-]+\.md', v) for v in data.get('references', [])):
        raise ValueError('Expected references/<name>.md')
    return Skill(name, data['description'], path, *(tuple(data.get(k, [])) for k in ('keywords', 'tools', 'dependencies', 'references')))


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
        explicit = set(re.findall(r'(?<!\w)\$(' + NAME + r')(?![\w-])', task))
        selected, skipped = {}, dict(self.errors)
        text = task.casefold()
        matches = {s.name: sum(bool(re.search(r'(?<!\w)' + re.escape(k.casefold()) + r'(?!\w)', text))
                               for k in s.keywords) for s in self.skills.values()}
        # For manifests without triggers require two shared descriptive terms.
        words = set(re.findall(r'\w{5,}', text))
        for skill in self.skills.values():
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
                skill = self.skills.get(key)
                if not skill:
                    raise ValueError('missing or invalid skill: ' + key)
                missing = set(skill.tools) - set(available)
                if missing:
                    raise ValueError('unavailable tools: ' + ', '.join(sorted(missing)))
                if len(ancestors) >= 8 or len(pending) >= 16:
                    raise ValueError('skill dependency limit exceeded')
                for dep in skill.dependencies:
                    include(dep, (*ancestors, key))
                if skill.path.resolve() != skill.path:
                    raise ValueError('linked skill')
                with skill.path.open('rb') as stream:
                    if _metadata(stream, skill.path) != skill:
                        raise ValueError('skill changed during discovery')
                    raw = stream.read(16385)
                if len(raw) > 16384 or not raw.strip():
                    raise ValueError('skill body must be 1–16384 bytes')
                for reference in skill.references:
                    path = skill.path.parent / reference
                    if path.resolve() != path or not path.is_file():
                        raise ValueError('Missing or linked skill reference')
                    with path.open('rb') as source:
                        raw += b'\n\n' + reference.encode() + b'\n' + source.read(16385 - len(raw))
                    if len(raw) > 16384:
                        raise ValueError('Skill and references exceed 16384 bytes')
                pending[key] = {'name': key, 'instructions': redact(raw.decode('utf-8').strip(), secrets),
                                'sha256': hashlib.sha256(raw).hexdigest()}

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
    registry = SkillRegistry(project)
    skills, skipped = registry.resolve(task, available, budget=min(8192, window // 8),
                                       secrets=(getattr(planner, 'api_key', None),))
    if skills:
        planner.context_extensions = dict(extensions, skills=skills)
    if skills or skipped:
        emit({'kind': 'skill_selection', 'active': [{'name': s['name'], 'sha256': s['sha256']} for s in skills],
              'skipped': skipped, 'estimated_tokens': estimate_tokens(skills) if skills else 0})
