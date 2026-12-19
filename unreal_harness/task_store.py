"""Project-bound task checkpoints and conservative recovery of interrupted requests."""
import copy
import json
import logging
import re
import os
from pathlib import Path

from .action_contract import validate_document
from .execution import validate_response, UnrealExecutionError
from .permissions import MODES


def project_root(project):
    root = Path(project).expanduser().resolve()
    return root.parent if root.suffix.lower() == ".uproject" else root


def save_task(project, state, *, cursor=None):
    """Publish a small checkpoint after flushing append-only evidence records."""
    root = project_root(project)
    ident = state['task_id']
    if not re.fullmatch(r'[0-9a-f]{32}', ident) or project_root(state['project']) != root:
        raise ValueError('Invalid checkpoint identity')
    path = root / 'Saved/HarnessTasks' / (ident + '.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    # An explicit writer owns an immutable prefix. Legacy callers retain full validation.
    signature = (path.stat().st_mtime_ns, path.stat().st_size) if path.exists() else None
    fast = cursor is not None and cursor.get('task_id') == ident and cursor.get('signature') == signature
    old = cursor['prefix'] if fast else (load_task(root, ident) if path.exists() else {})
    if not fast and state['events'][:len(old.get('events', []))] != old.get('events', []):
        raise ValueError('Recorded events cannot be rewritten')
    if state.get('status') != 'running':
        temporary = path.with_suffix('.tmp')
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
        temporary.replace(path)
        return path
    journal = path.with_suffix('.jsonl')
    committed = 0
    if path.exists():
        manifest = json.loads(path.read_text(encoding='utf8'))
        committed = manifest.get('evidence_journal', {}).get('bytes', 0)
    with journal.open('a+b') as stream:
        stream.truncate(committed)
        stream.seek(committed)
        for key in ('events', 'history'):
            prior = old.get(key, []) if committed else []
            start = cursor['counts'][key] if fast else 0
            if len(state[key]) < start:
                raise ValueError('Evidence prefix cannot shrink')
            for index in range(start, len(state[key])):
                value = state[key][index]
                if index >= len(prior) or prior[index] != value:
                    stream.write((json.dumps({'key': key, 'index': index, 'value': value}, ensure_ascii=False) + '\n').encode('utf8'))
        stream.flush()
        os.fsync(stream.fileno())
        size = stream.tell()
    manifest = {k: v for k, v in state.items() if k not in ('events', 'history')}
    manifest['evidence_journal'] = {'bytes': size, 'events': len(state['events']), 'history': len(state['history'])}
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(manifest, ensure_ascii=False) + '\n', encoding='utf8')
    temporary.replace(path)
    if cursor is not None:
        cursor.update(task_id=ident, signature=(path.stat().st_mtime_ns, path.stat().st_size),
                      counts={k: len(state[k]) for k in ('events', 'history')}, prefix={})
    return path


def _hydrate_journal(state, path):
    reference = state.pop('evidence_journal', None)
    if reference is None:
        return state
    if not isinstance(reference, dict) or any(type(reference.get(k)) is not int or reference[k] < 0 for k in ('bytes', 'events', 'history')):
        raise ValueError('Invalid evidence journal reference')
    with path.with_suffix('.jsonl').open('rb') as stream:
        raw = stream.read(reference['bytes'])
    if len(raw) != reference['bytes']:
        raise ValueError('Truncated evidence journal')
    rows = {'events': {}, 'history': {}}
    for line in raw.splitlines():
        item = json.loads(line)
        key, index = item['key'], item['index']
        if key not in rows or type(index) is not int or not 0 <= index < reference[key]:
            raise ValueError('Invalid evidence journal entry')
        rows[key][index] = item['value']
    for key in rows:
        if len(rows[key]) != reference[key]:
            raise ValueError('Incomplete evidence journal')
        state[key] = [rows[key][i] for i in range(reference[key])]
    return state


def load_task(project, task_id):
    if not isinstance(task_id, str) or not re.fullmatch(r"[0-9a-f]{32}", task_id):
        raise ValueError("Task ID must be 32 lowercase hexadecimal characters")
    root = project_root(project)
    path = root / "Saved/HarnessTasks" / (task_id + ".json")
    if not path.resolve().is_relative_to(root):
        raise ValueError("Task checkpoint is outside the project")
    if path.is_file():
        state = _hydrate_journal(json.loads(path.read_text(encoding="utf-8")), path)
    else:
        from .memory import ProjectMemory
        state = ProjectMemory(root).load_checkpoint(task_id)
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise ValueError("Unsupported task checkpoint; older traces cannot be resumed")
    if not isinstance(state.get("project"), str) or not state["project"]:
        raise ValueError("Checkpoint has no project identity")
    if state.get("task_id") != task_id or project_root(state["project"]) != root:
        raise ValueError("Task checkpoint belongs to another project or task")
    if not isinstance(state.get("task"), str) or not state["task"].strip():
        raise ValueError("Checkpoint has no task")
    if type(state.get("read_only")) is not bool or not isinstance(state.get("report"), dict):
        raise ValueError("Invalid checkpoint settings")
    if state.get("permissions", "auto") not in MODES or (state.get("permissions") == "read-only" and not state["read_only"]):
        raise ValueError("Invalid checkpoint permissions")
    if type(state.get("play_only", False)) is not bool or (state.get("play_only") and not state["read_only"]):
        raise ValueError("Invalid checkpoint Play policy")
    for key in ("criteria", "history", "events"):
        if not isinstance(state.get(key), list) or any(not isinstance(item, dict) for item in state[key]):
            raise ValueError("Invalid checkpoint " + key)
    if state.get("verify") is not None:
        validate_document(state["verify"])
    return state


def recover_task(project, state):
    """Never infer completion from current object existence or replay a request."""
    state = copy.deepcopy(state)
    requests = {}
    answered = set()
    for event in state["events"]:
        if event.get("kind") == "unreal_request":
            document = event.get("document")
            validate_document(document)
            ident = document.get("run_id")
            if not isinstance(ident, str) or not ident:
                raise ValueError("Checkpoint request lacks a correlation ID")
            requests[ident] = document
        elif event.get("kind") == "unreal_response":
            ident = event.get("request_id")
            result = event.get("result")
            if ident not in requests:
                raise ValueError("Checkpoint response has no matching request")
            validate_response(result, requests[ident], correlation=False)
            answered.add(ident)
    root = project_root(project)
    for ident, document in requests.items():
        if ident in answered:
            continue
        candidates = [root / "Content/Python/result.json"]
        candidates.extend((root / "Saved/HarnessAudit").glob("*.json"))
        recovered = None
        for path in candidates:
            try:
                envelope = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(envelope, dict):
                continue
            result = envelope.get("result", envelope)
            if isinstance(result, dict) and result.get("run_id") == ident:
                try:
                    validate_response(result, document)
                except (ValueError, TypeError, UnrealExecutionError):
                    continue
                recovered = result
                break
        if recovered is None:
            raise RuntimeError("Cannot continue: request " + ident + " has no confirmed result. Check Unreal result.json; the request will not be replayed.")
        state["events"].append({"kind": "unreal_response", "phase": "recovered", "request_id": ident, "result": recovered})
        state["history"].append({"phase": "recovered", "document": document, "result": recovered})
    return state


def _checkpoint_paths(root, *, newest_first):
    dated = []
    for path in (root / "Saved/HarnessTasks").glob("*.json"):
        try:
            modified = path.stat().st_mtime_ns
        except FileNotFoundError:
            continue
        except OSError:
            modified = 0  # Keep unreadable files visible to the caller's error handling.
        dated.append((modified, path))
    return [path for _, path in sorted(dated, key=lambda item: item[0], reverse=newest_first)]


def list_tasks(project):
    root = project_root(project)
    summaries = []
    from .memory import MemoryStoreError, ProjectMemory
    paths = _checkpoint_paths(root, newest_first=True)
    known = {path.stem for path in paths}
    try:
        stored_ids = ProjectMemory(root).task_ids()
    except MemoryStoreError as exc:
        if not paths:
            raise
        logging.getLogger(__name__).warning("SQLite unavailable, listing only JSON checkpoints: %s", exc)
        stored_ids = []
    paths.extend(root / "Saved/HarnessTasks" / (ident + ".json") for ident in stored_ids if ident not in known)
    for path in paths:
        try:
            state = load_task(root, path.stem)
            summaries.append({"task_id": state["task_id"], "task": state["task"],
                              "status": "unfinished" if state.get("status") == "running" else state.get("status", "unfinished"), "phase": state["report"].get("phase"),
                              "parent_task_id": state.get("parent_task_id")})
        except (OSError, ValueError, TypeError) as exc:
            summaries.append({"task_id": path.stem, "status": "unreadable", "error": str(exc)})
    return summaries


def import_checkpoints(project, memory=None):
    """Index valid legacy checkpoints without rewriting their JSON files."""
    from .memory import ProjectMemory
    memory = memory or ProjectMemory(project)
    imported, errors = 0, []
    for path in _checkpoint_paths(project_root(project), newest_first=False):
        try:
            memory.save(load_task(project, path.stem))
            imported += 1
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors.append({"task_id": path.stem, "error": str(exc)})
    memory.finish_import()
    return {"imported": imported, "errors": errors}
