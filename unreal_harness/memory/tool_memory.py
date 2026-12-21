"""Persist identities of explicitly studied tool contracts, never project evidence.

Schemas are rebuilt from the current, permission-filtered runtime catalog. A saved
entry cannot grant access to an action or override a changed runtime contract.
"""
import copy
import hashlib
import json

from ..unreal.guidance import tool_help


VERSION = 1
DEFAULT_LIMIT = 12


def _fingerprint(meta):
    contract = {key: meta.get(key) for key in (
        'name', 'mutates', 'arguments_schema', 'result_schema', 'usage', 'description', 'example')}
    encoded = json.dumps(contract, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(encoded.encode('utf8')).hexdigest()


def _limit(value):
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 100:
        raise ValueError('Tool memory limit must be between 1 and 100')
    return value


def restore_tool_memory(saved, catalog, events=(), history=(), phase='action', limit=DEFAULT_LIMIT):
    """Restore an LRU checkpoint and merge explicit exact-action help evidence.

    Pass only events/history from the current runtime epoch. Older checkpoints
    are accepted through their fingerprint. Search results, model requests and
    ordinary tool executions never count as having studied the full contract.
    """
    _limit(limit)
    available = {meta['name']: meta for meta in catalog}
    learned = {}
    if (isinstance(saved, dict) and saved.get('version') == VERSION
            and isinstance(saved.get('contracts'), list)):
        for item in saved['contracts'][-100:]:
            if not isinstance(item, dict):
                continue
            name = item.get('name')
            if isinstance(name, str) and name in available and item.get('fingerprint') == _fingerprint(available[name]):
                learned[name] = {'name': name, 'fingerprint': item['fingerprint']}

    def observe(entry):
        if not isinstance(entry, dict):
            return
        result = entry.get('result')
        if not isinstance(result, dict):
            return
        name = result.get('name')
        meta = available.get(name) if isinstance(name, str) else None
        # Exact help includes the complete schema. Do not promote search matches.
        if (meta is None or 'arguments_schema' not in result
                or result['arguments_schema'] != meta.get('arguments_schema')
                or result.get('mutates') != meta.get('mutates')
                or result.get('result_schema', {}) != meta.get('result_schema', {})):
            return
        current = tool_help(catalog, name, phase)
        if any(result.get(key) != current.get(key) for key in ('description', 'usage', 'example')):
            return
        learned.pop(name, None)
        learned[name] = {'name': name, 'fingerprint': _fingerprint(meta)}

    for entry in history:
        if isinstance(entry, dict) and entry.get('phase') == 'tool_help':
            observe(entry)
    for event in events:
        if isinstance(event, dict) and event.get('kind') == 'tool_help':
            observe(event)
    return {'version': VERSION, 'contracts': list(learned.values())[-limit:]}


def tool_memory_context(memory, catalog, phase='action'):
    """Expand only still-available, unchanged contracts for the current phase."""
    valid = restore_tool_memory(memory, catalog, limit=100)
    metas = {meta['name']: meta for meta in catalog}
    known, contracts = {}, []
    for item in valid['contracts']:
        name = item['name']
        meta = metas[name]
        known[name] = tool_help(catalog, name, phase)
        contracts.append(dict(item, mutates=meta['mutates'],
                              arguments_schema=copy.deepcopy(meta['arguments_schema']),
                              result_schema=copy.deepcopy(meta.get('result_schema', {}))))
    return {'known_help': known, 'learned_contracts': contracts}
