"""Project-local procedural hints derived from attributed verification evidence.

Only registered action names are stored. Task prose, argument values, model
instructions and result payloads never enter this store. Hints authorize nothing.
"""
import hashlib
import json
import re
import sqlite3
from pathlib import Path

from ..unreal.contracts.action_contract import ACTION_METADATA, is_mutating

LIMIT = 64
_TOPICS = {
    'material': ('material', 'материал'), 'blueprint': ('blueprint', 'блюпринт'),
    'level': ('level', 'map', 'scene', 'уров', 'карт', 'сцен'),
    'input': ('input', 'control', 'ввод', 'управл'),
    'widget': ('widget', 'hud', 'interface', 'интерфейс'),
    'graph': ('graph', 'node', 'граф', 'узел', 'узлы'),
    'content': ('folder', 'content', 'папк', 'каталог'),
    'gameplay': ('play', 'gameplay', 'игр', 'поведен'),
}


def _topics(task):
    words = re.findall(r'[a-zа-яё]+', str(task).casefold())
    return {name for name, stems in _TOPICS.items() if any(
        word.startswith(stem) for word in words for stem in stems)}


def _connect(root):
    root = Path(root).resolve(strict=True)
    target = root / 'Saved' / 'HarnessMemory' / 'procedures.sqlite3'
    for path in (root / 'Saved', target.parent, target):
        if path.is_symlink() or (path.exists() and root not in path.resolve().parents):
            raise ValueError('Procedural memory must remain inside the project')
    target.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(target), timeout=10)
    db.execute('CREATE TABLE IF NOT EXISTS procedures (key TEXT PRIMARY KEY, body TEXT NOT NULL, '
               'successes INTEGER NOT NULL, contradictions INTEGER NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS attempts (id TEXT PRIMARY KEY)')
    return db


def _sequence(history):
    sequence = []
    for entry in history:
        document, result = entry.get('document') or {}, entry.get('result') or {}
        if document.get('dry_run') or result.get('dry_run'):
            continue
        replies = {c.get('id'): c for c in result.get('commands', [])}
        for cmd in document.get('commands', []):
            if cmd.get('action') not in ACTION_METADATA or not is_mutating(cmd):
                continue
            reply = replies.get(cmd.get('id'), {})
            if (reply.get('action') != cmd['action'] or reply.get('success') is not True
                    or reply.get('skipped') or reply.get('execution_status') == 'unknown'):
                return []
            if not sequence or sequence[-1] != cmd['action']:
                sequence.append(cmd['action'])
    return sequence if len(sequence) <= 24 else []


def learn(root, task, result):
    """Record verified methods or contradict a known method after a failed check.

    A failed provider call or missing acceptance never discredits a procedure.
    Return whether a new supported observation was committed.
    """
    ident = result.get('task_id', '')
    if not isinstance(ident, str) or not re.fullmatch('[a-f0-9]{32}', ident):
        return False
    checks = result.get('latest_acceptance') or []
    if (not checks or result.get('acceptance_stale') or result.get('phase') not in {'verify', 'verification'}
            or any(type(c.get('success')) is not bool for c in checks)):
        return False
    verified = result.get('success') is True and all(c['success'] for c in checks)
    contradicted = result.get('success') is False and any(not c['success'] for c in checks)
    history = result.get('history') or []
    acceptance = next((h for h in reversed(history) if h.get('phase') == 'acceptance'), {})
    recorded = acceptance.get('checks') or []
    if recorded != checks or not acceptance.get('results'):
        return False
    at = next(i for i in range(len(history)-1, -1, -1) if history[i] is acceptance)
    if any(is_mutating(c) for h in history[at+1:] for c in (h.get('document') or {}).get('commands', [])):
        return False
    if verified and any(r.get('success') is not True or not r.get('commands')
                        or any(c.get('success') is not True or c.get('skipped')
                               or c.get('execution_status') == 'unknown' for c in r['commands'])
                        for r in acceptance['results']):
        return False
    actions = _sequence(history)
    probes = sorted({c.get('action') for r in acceptance['results'] for c in r.get('commands', [])
                     if c.get('action') in ACTION_METADATA})
    if not actions or not probes or not (verified or contradicted):
        return False
    body = dict(actions=actions, probes=probes, topics=sorted(_topics(task)))
    key = hashlib.sha256(json.dumps([actions, probes], sort_keys=True).encode()).hexdigest()
    db = _connect(root)
    try:
        with db:
            if db.execute('SELECT 1 FROM attempts WHERE id=?', (ident,)).fetchone():
                return False
            old = db.execute('SELECT successes, contradictions FROM procedures WHERE key=?', (key,)).fetchone()
            if not verified and old is None:
                return False
            db.execute('INSERT INTO attempts VALUES (?)', (ident,))
            wins, losses = old or (0, 0)
            db.execute('INSERT OR REPLACE INTO procedures VALUES (?,?,?,?)',
                       (key, json.dumps(body), wins + int(verified), losses + int(contradicted)))
            db.execute('DELETE FROM procedures WHERE key NOT IN (SELECT key FROM procedures '
                       'ORDER BY successes-contradictions DESC, key LIMIT ?)', (LIMIT,))
        return True
    finally:
        db.close()


def recall(root, task, available):
    """Return bounded advisory methods compatible with the current tool catalog."""
    target = Path(root) / 'Saved/HarnessMemory/procedures.sqlite3'
    if not target.exists():
        return []
    topics, names = _topics(task), set(available)
    if not topics:
        return []
    db = _connect(root)
    try:
        rows = db.execute('SELECT key,body,successes,contradictions FROM procedures').fetchall()
    finally:
        db.close()
    matches = []
    for key, raw, wins, losses in rows:
        body = json.loads(raw)
        score = len(topics & set(body['topics']))
        if not score or losses or not set(body['actions'] + body['probes']) <= names:
            continue
        matches.append((score, wins, key, dict(procedure_id=key, actions=body['actions'],
                        verification_tools=body['probes'], confirmed_attempts=wins,
                        guidance='Historical method only. Inspect current state, preserve requirements '
                                 'and permissions, and verify the outcome before reporting success.')))
    return [row[3] for row in sorted(matches, key=lambda row: (-row[0], -row[1], row[2]))[:3]]
