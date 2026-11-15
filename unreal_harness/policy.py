"""Shared pre-execution policy for both agent loops and deterministic recipes."""
import copy
import re
from .action_contract import validate_document, expand_document_recipes, is_mutating


def missing_explicit_capability(task, available):
    """Recognize explicit bulk level cleanup, not arbitrary uses of 'delete'."""
    text = task.strip().casefold()
    if 'level.delete_all_actors' in available:
        return None
    explicit_cleanup = re.match(r'^(?:clear|empty)\s+(?:the\s+)?(?:current\s+)?(?:level|map|scene)\b|^очист(?:и|ить)\s+(?:текущ\w*\s+)?(?:карту|уровень|сцену)\b', text)
    delete = re.match(r'^(?:delete|remove|destroy|удал(?:и|ить)|убер(?:и|ите)|сотр(?:и|ите))\b', text)
    all_actors = re.search(r'\b(?:all\s+(?:the\s+)?actors|все\s+актор\w*)\b', text)
    all_level_objects = (
        re.search(r'\b(?:all\s+(?:the\s+)?objects|все\s+объект\w*|всё|все)\b', text)
        and re.search(r'\b(?:level|map|scene|карт[аеуы]|уровн[еяь]|сцен[аеуы])\b', text)
    )
    if explicit_cleanup or (delete and (all_actors or all_level_objects)):
        return 'Массовая очистка уровня не поддерживается. Для одного актора используйте /delete <точная метка>.'
    return None


def infer_read_only(task):
    """Conservative permission guard for explicit read requests, not a planner."""
    if not isinstance(task, str):
        return False
    text = task.strip().casefold()
    if any(p in text for p in ('only read', 'read-only', 'read only', 'только чтение', 'ничего не меняй', 'не изменяй', 'без изменений')):
        return True
    starts_read = re.match(r'^(read|inspect|show|list|прочитай|прочитать|покажи|посмотри|осмотри|проверь)\b', text)
    writes = re.search(r'\b(create|set|modify|change|add|save|delete|remove|созда\w*|сдела\w*|измен\w*|установ\w*|постав\w*|добав\w*|сохран\w*|исправ\w*|удал\w*)\b', text)
    return bool(starts_read and not writes)


def read_catalog(catalog):
    """Expose literal read backend calls without advertising mutation permission."""
    result = []
    for meta in catalog:
        if not meta['mutates']:
            result.append(copy.deepcopy(meta))
        elif meta['name'] == 'backend.operation':
            scoped = copy.deepcopy(meta)
            scoped['mutates'] = scoped['mutating'] = False
            scoped.setdefault('usage', {})['access'] = 'read'
            scoped['usage']['permissions'] = ['project.read']
            scoped['usage']['side_effects'] = 'No project mutation; operation is restricted to validate/inspect/diagnostics.'
            scoped['arguments_schema']['properties']['operation'] = {'enum': ['validate', 'inspect', 'diagnostics']}
            scoped['description'] += ' This phase permits only literal validate/inspect/diagnostics operations.'
            result.append(scoped)
    return result


def authorize(document, available=None, *, read_only=False, reconcile=False, max_mutations=None, max_reads=None):
    validate_document(document)
    document = expand_document_recipes(document)[0]
    document.pop('recipes', None)
    validate_document(document, expanded=True)
    commands = document['commands']
    if available is not None and any(c['action'] not in available for c in commands):
        raise ValueError('Plan uses unavailable actions')
    writes = sum(is_mutating(c) for c in commands)
    if (read_only or reconcile) and writes:
        raise ValueError('This phase permits only read-only commands')
    if max_mutations is not None and writes > max_mutations:
        raise ValueError('Step exceeds mutation budget')
    if max_reads is not None and len(commands) - writes > max_reads:
        raise ValueError('Step exceeds safe read budget')
    return document
