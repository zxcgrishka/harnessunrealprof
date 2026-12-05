"""Secret-safe model audit and conservative context accounting."""
import copy
import json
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
