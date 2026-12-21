"""Read and validate skill documents and their bounded references."""
import re
import hashlib
from ..diagnostics.observability import redact
from .types import NAME, LISTS, Skill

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


def load_instructions(skill, secrets=()):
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
    return {'name': skill.name, 'instructions': redact(raw.decode('utf-8').strip(), secrets),
                    'sha256': hashlib.sha256(raw).hexdigest()}
