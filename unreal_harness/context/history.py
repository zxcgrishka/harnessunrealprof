"""Session history compaction and project identity."""
import copy
import hashlib
import json

class SessionCompactor:
    """Install a local replacement history with durable addresses and protected decisions."""
    def compact(self, state, *, keep=6, previous=None):
        if type(keep) is not int or keep < 2:
            raise ValueError('Compaction must retain at least two recent records')
        history, events = state.get('history', []), state.get('events', [])
        boundary = max(0, len(history) - keep)
        previous_boundary = (previous or {}).get('history_offset', 0)
        if boundary <= previous_boundary:
            return previous
        pending, changes, decisions = {}, set(), []
        for seq, event in enumerate(events):
            if event.get('kind') == 'unreal_request' and not event['document'].get('dry_run'):
                pending[event['document'].get('run_id')] = seq
            elif event.get('kind') == 'unreal_response':
                pending.pop(event.get('request_id'), None)
                changes.update(event.get('result', {}).get('changed_objects', []))
            elif event.get('kind') == 'approval_decision':
                decisions.append({'seq': seq, 'batch_id': event['batch_id'], 'approved': event['approved']})
        protected = {'task': state['task'], 'criteria': copy.deepcopy(state.get('criteria', [])),
                     'authority': copy.deepcopy(state.get('authority')), 'plan': copy.deepcopy(state.get('active_plan')),
                     'pending_requests': pending, 'confirmed_changes': sorted(changes), 'approvals': decisions,
                     'remaining_checks': copy.deepcopy(state.get('report', {}).get('remaining_checks', []))}
        return {'version': (previous or {}).get('version', 0) + 1, 'history_offset': boundary,
                'archive_task_id': state['task_id'], 'source_event_count': len(events),
                'protected': protected, 'source_sha256': hashlib.sha256(json.dumps(
                    protected, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
                'method': 'local_deterministic'}

    def context(self, state, *, keep=6, previous=None):
        boundary = self.compact(state, keep=keep, previous=previous)
        offset = (boundary or {}).get('history_offset', 0)
        return {'history': copy.deepcopy(state.get('history', [])[offset:]), 'compaction': boundary}


def knowledge_scope(project, capabilities):
    """Only share historical hints inside a known checkout and Editor world."""
    from ..session.paths import project_root
    root = project_root(project)
    world = capabilities.get('editor_world')
    process = capabilities.get('editor_process')
    if not world or not process:
        return None
    head = root / '.git' / 'HEAD'
    try:
        branch = head.read_text(encoding='utf8').strip()
        ref = branch.removeprefix('ref: ')
        if ref.startswith('refs/heads/') and '..' not in ref:
            branch += (root / '.git' / ref).read_text(encoding='utf8').strip()
    except OSError:
        branch = str(root)
    return hashlib.sha256(json.dumps([branch, world, process, capabilities.get('contract_fingerprint')]).encode()).hexdigest()
