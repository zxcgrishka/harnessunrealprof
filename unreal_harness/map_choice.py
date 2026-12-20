"""Resolve a conditional map destination only from confirmed project evidence."""
import re


_FALLBACK = re.compile(
    r'\b(?:если\s+(?=[^,;\n]*\b(?:карт\w*|уров\w*)\b)[^,;\n.!?]*\b(?:нет|отсутствует|не найдена?|не найдено)'
    r'|if\s+(?:there\s+is\s+)?no\s+[^,;\n.!?]*\b(?:map|level)\b(?:\s+(?:exists|is available|was found))?)'
    r'\s*,?\s*(?:то\s+|then\s+)?(?:создай|создать|create)\s+'
    r'(?:(?:новую|новый|a|new|карту|уровень|map|level|at)\s+)*'
    r'[\x60"\']?(?P<path>/Game(?:/\w+)+(?:\.\w+)?)'
    r'(?=[\x60"\']?(?:[;,\n]|[.!?](?:\s|$)|$))', re.IGNORECASE)


def map_choice(task, history):
    """Return one evidenced alternative, never infer suitability from search hits."""
    if not isinstance(task, str):
        return None
    matches = list(_FALLBACK.finditer(task))
    if len(matches) != 1:
        return None
    match = matches[0]
    root = re.search(r'/Game(?:/\w+)*', task[match.start():match.start('path')])
    world = None
    confirmed = set()
    for entry in history or ():
        if not isinstance(entry, dict):
            continue
        if 'preflight' in entry.get('phase', '') or (entry.get('document') or {}).get('dry_run'):
            continue
        result = entry.get('result') or {}
        if not isinstance(result, dict) or result.get('dry_run') or result.get('execution_status') == 'unknown':
            continue
        for reply in result.get('commands', []):
            if not isinstance(reply, dict) or reply.get('success') is not True or reply.get('skipped'):
                continue
            data = reply.get('data') or {}
            if not isinstance(data, dict):
                continue
            if reply.get('action') in ('project.inspect_state', 'gameplay.inspect_level', 'level.open'):
                world = data.get('world')
            elif (reply.get('action') == 'asset.inspect' and data.get('class') == '/Script/Engine.World'
                  and data.get('exists_on_disk') is True and isinstance(data.get('path'), str)):
                confirmed.add(data['path'])
    if not isinstance(world, str) or world not in confirmed or not world.startswith((root[0] if root else '/Game') + '/'):
        return None
    return {'world': world, 'fallback': match['path'], 'span': match.span('path')}


def selected_world_checked(choice, criteria):
    """An existence check alone does not establish which world will be used."""
    for criterion in criteria:
        if not isinstance(criterion, dict) or criterion.get('operator') != 'equals':
            continue
        probe = criterion.get('command')
        if not isinstance(probe, dict) or probe.get('action') not in ('gameplay.inspect_level', 'project.inspect_state'):
            continue
        field, value = criterion.get('path'), criterion.get('value')
        if field == '' and isinstance(value, dict):
            field, value = 'world', value.get('world')
        if field == 'world' and value == choice['world']:
            return True
    return False


def resolved_text(task, choice):
    start, end = choice['span']
    return task[:start] + choice['world'] + task[end:]
