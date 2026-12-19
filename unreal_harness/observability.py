"""Secret-safe model audit and conservative context accounting."""
import copy
import json
import math
import re

SECRET_KEYS = {'api_key', 'apikey', 'authorization', 'access_token', 'refresh_token', 'password', 'secret', 'token'}


def redact(value, secrets=()):
    if isinstance(value, dict):
        return {key: '[REDACTED]' if str(key).lower().replace('-', '_') in SECRET_KEYS else redact(item, secrets)
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if isinstance(secret, str) and secret:
                value = value.replace(secret, '[REDACTED]')
        value = re.sub(r'(?i)Bearer\s+[^\s"\']+', 'Bearer [REDACTED]', value)
        value = re.sub(r'(?i)((?:api[_-]?key|password|access_token|authorization)["\']?\s*[:=]\s*["\']?)[^\s,"\'}]+', r'\1[REDACTED]', value)
    return value


def estimate_tokens(value):
    # Conservative UTF-8 byte estimate, not a model tokenizer or usage count.
    serialized = re.sub(r'data:image/[a-zA-Z0-9.+/-]+;base64,[A-Za-z0-9+/=]+', 'x' * 1024, json.dumps(value, ensure_ascii=False))
    return (len(serialized.encode('utf-8')) + 1) // 2


IDENTIFIERS = {'id', 'name', 'label', 'path', 'object', 'asset', 'class', 'blueprint', 'material', 'material_instance', 'actor_name', 'actor_label'}


def _spatial_references(previous):
    def vector(value):
        return (isinstance(value, list) and len(value) == 3
                and all(type(v) in (int, float) and math.isfinite(v) for v in value))

    references = []
    task = previous.get('task', '')
    if isinstance(task, str):
        number = r'([-+]?(?:\d+(?:\.\d*)?|\.\d+))'
        coordinates = r'\bX\s*=\s*' + number + r'\s*,?\s*Y\s*=\s*' + number + r'\s*,?\s*Z\s*=\s*' + number + r'(?![\w.])'
        for clarification in re.findall(r'User clarification:\s*([^\n]+)', task):
            match = re.search(coordinates, clarification, re.I)
            if match and re.search(r'\b(?:центр\w*|center|centre)\b', clarification, re.I):
                location = [float(v) for v in match.groups()]
                if vector(location):
                    references = [{'name': 'user_center', 'location': location,
                                   'source': 'user_clarification', 'verified': False}]
    latest = next((entry for entry in reversed(previous.get('history') or [])
                   if isinstance(entry, dict) and entry.get('phase') == 'acceptance'), {})
    for check in latest.get('checks', []):
        expected = check.get('expected') if isinstance(check, dict) else None
        if not (isinstance(check, dict) and check.get('success') is True and check.get('operator') == 'contains'
                and isinstance(expected, dict) and isinstance(expected.get('label'), str)
                and len(expected['label'].encode('utf-8')) <= 128):
            continue
        actual = check.get('actual')
        matches = [actor for actor in actual if isinstance(actor, dict) and actor.get('label') == expected['label']] if isinstance(actual, list) else []
        if len(matches) == 1 and vector(matches[0].get('location')):
            references.append({'name': expected['label'], 'location': list(matches[0]['location']),
                               'source': 'acceptance', 'verified': True})
    # A summarized handoff has no history. Retain its explicit provenance on
    # subsequent projection instead of deriving coordinates from shortened text.
    for reference in previous.get('spatial_references') or []:
        if not isinstance(reference, dict):
            continue
        name, source = reference.get('name'), reference.get('source')
        if (isinstance(name, str) and len(name.encode('utf-8')) <= 128
                and source in {'acceptance', 'user_clarification'} and vector(reference.get('location'))
                and reference.get('verified') is (source == 'acceptance')
                and not any(item['name'] == name for item in references)):
            references.append({key: reference[key] for key in ('name', 'location', 'source', 'verified')})
    return references


def summarize_previous_task(previous):
    """Bound a handoff in UTF-8 bytes, leaving evidence in its original audit."""
    if not isinstance(previous, dict) or not previous:
        return None
    summary = {}
    task_id = previous.get('task_id')
    if isinstance(task_id, str) and len(task_id) <= 128:
        summary['task_id'] = task_id
        summary['history_available_in_archive'] = True
    task = previous.get('task')
    if isinstance(task, str):
        raw = task.encode('utf-8')
        summary['task'] = raw[:480].decode('utf-8', errors='ignore') + ('…' if len(raw) > 480 else '')
    summary['targets'] = []
    for reference in _spatial_references(previous):
        current = summary.get('spatial_references', [])
        candidate = {**summary, 'spatial_references': [*current, reference]}
        if len(json.dumps(candidate, ensure_ascii=False).encode('utf-8')) <= 2048:
            summary['spatial_references'] = candidate['spatial_references']
        if len(summary.get('spatial_references', [])) == 6:
            break
    candidates = list(previous.get('targets') or [])
    candidates.extend({'path': p} for p in previous.get('changed_objects', []) if isinstance(p, str))
    for entry in reversed(previous.get('history') or []):
        if not isinstance(entry, dict) or 'preflight' in entry.get('phase', ''):
            continue
        result = entry.get('result') or {}
        for command in (entry.get('document') or {}).get('commands', []):
            args = command.get('arguments', {})
            candidates.append({key: args[key] for key in ('object', 'asset', 'blueprint', 'material', 'material_instance', 'actor_label', 'actor_name')
                               if isinstance(args.get(key), str)})
        candidates.extend({'path': p} for p in result.get('changed_objects', []) if isinstance(p, str))
        for command in result.get('commands', []):
            if not isinstance(command, dict) or not command.get('changed_objects'):
                continue
            data = command.get('data') or {}
            if isinstance(data, dict):
                candidates.append({key: data[key] for key in (
                    'actor_label', 'actor_name', 'label', 'asset_path', 'blueprint', 'object', 'path'
                ) if isinstance(data.get(key), str)})
    keys = {'path', 'actor_label', 'actor_name', 'label', 'asset_path', 'blueprint', 'object', 'asset', 'material', 'material_instance'}
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        target = {k: v for k, v in candidate.items()
                  if k in keys and isinstance(v, str) and len(v.encode('utf-8')) <= 512}
        if not target or target in summary['targets']:
            continue
        if len(json.dumps({**summary, 'targets': [*summary['targets'], target]}, ensure_ascii=False).encode('utf-8')) <= 2048:
            summary['targets'].append(target)
        if len(summary['targets']) == 12:
            break
    return summary


def project_observation(value, limit=6, key='', targets=()):
    if isinstance(value, list):
        if len(value) <= limit:
            return [project_observation(item, limit, key, targets) for item in value]
        indices = relevant_indices(value, targets, limit)
        selected = [value[i] for i in indices]
        identities = [{k: v for k, v in item.items() if k in IDENTIFIERS} for item in selected if isinstance(item, dict)]
        return {'items': [project_observation(item, limit, key, targets) for item in selected],
                'omitted_items': len(value) - limit, 'total_items': len(value),
                'selected_indices': indices,
                'identities': identities,
                'omitted_identity_records': max(0, len(value) - limit),
                'details_available': 'recall archive event/field with offset, or focused native query'}
    if isinstance(value, dict):
        return {k: project_observation(v, limit, k, targets) for k, v in value.items()}
    if isinstance(value, str) and len(value) > 1200 and key not in IDENTIFIERS:
        return {'preview': value[:1200], 'omitted_characters': len(value) - 1200,
                'details_available': 'recall archive with event/field/offset'}
    return copy.deepcopy(value)


def relevant_indices(values, targets, limit):
    texts = [str(t).casefold() for t in targets if t]
    def score(item):
        identities = [v for k, v in item.items() if k in IDENTIFIERS] if isinstance(item, dict) else [item] if isinstance(item, str) else []
        return sum(isinstance(v, str) and len(v) > 2 and any(v.casefold() in t for t in texts) for v in identities)
    indices = sorted(range(len(values)), key=lambda i: (-score(values[i]), i))[:limit]
    return indices
