"""Deterministic context assembly, provenance and bounded evidence selection."""
import copy
import hashlib
import json
import re
from dataclasses import dataclass

from .observability import estimate_tokens

PINNED = frozenset({'requested_evidence', 'decision_feedback', 'active_plan', 'compaction', 'task', 'criteria', 'critical_state', 'confirmed_changes', 'completed_changes',
                    'pending_proposal', 'project_conventions', 'capability_resolution', 'stage', 'phase'})
PRIORITIES = {'catalog': 90, 'available_mutations': 90, 'inspection_tools': 90,
              'observations': 75, 'history': 75, 'previous_task': 70, 'recovery': 90,
              'context_extensions': 65, 'memory': 45, 'working_summary': 45,
              'workflow_skills': 50, 'tool_directory': 20, 'examples': 10}


def deduplicate_context(context):
    """Keep exact repeated evidence once, with addresses in this same message.

    References describe presentation only. They are never command arguments or
    archive lookups, and preserve the surrounding provenance and freshness.
    """
    excluded = {'catalog', 'inspection_tools', 'tool_help', 'context_extensions'}
    preferred = ('task', 'criteria', 'active_plan', 'confirmed_changes', 'requested_evidence', 'history', 'observations')
    order = [key for key in preferred if key in context]
    order.extend(key for key in context if key not in order)
    seen = {}

    def project(value, path, root=False):
        if not isinstance(value, (dict, list, str)):
            return value
        if isinstance(value, dict) and 'context_reference' in value:
            return copy.deepcopy(value)
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        eligible = len(encoded) >= 256
        digest = hashlib.sha256(encoded.encode()).digest() if eligible else None
        previous = seen.get(digest) if eligible else None
        if previous is not None and not root and not path.startswith('/criteria/'):
            return {'context_reference': previous,
                    'notice': 'Exact duplicate. Read the value at this JSON Pointer in the current context.'}
        if eligible and previous is None:
            seen[digest] = path
        if isinstance(value, dict):
            return {key: project(item, path + '/' + str(key).replace('~', '~0').replace('/', '~1'))
                    for key, item in value.items()}
        if isinstance(value, list):
            return [project(item, path + '/' + str(index)) for index, item in enumerate(value)]
        return value

    result = {}
    for key in order:
        result[key] = (copy.deepcopy(context[key]) if key in excluded else
                       project(context[key], '/' + key.replace('~', '~0').replace('/', '~1'), root=key in preferred))
    return result


def context_limits(profile):
    window = min(profile['context_budget'], profile.get('server_context') or profile['context_budget'])
    return window, max(profile['response_reserve'], profile['max_output_tokens'])


class ContextBudgetExceeded(ValueError):
    def __init__(self, snapshot):
        self.snapshot = snapshot
        super().__init__('Input estimate {} + reserve {} exceeds context budget {}; no request submitted'.format(
            snapshot.estimated_tokens, snapshot.reserve, snapshot.window))


@dataclass
class ContextSnapshot:
    request: dict
    context: dict
    estimated_tokens: int
    before_tokens: int
    window: int
    reserve: int
    sections: list
    omitted: list

    def metrics(self):
        # Content and credentials never enter the context diagnostic event.
        return {'kind': 'context_snapshot', 'estimated_input_tokens': self.estimated_tokens,
                'before_estimated_tokens': self.before_tokens, 'window': self.window,
                'reserve': self.reserve, 'compacted': self.before_tokens != self.estimated_tokens,
                'sections': copy.deepcopy(self.sections), 'omitted_sections': list(self.omitted),
                'token_count_method': 'UTF-8 bytes / 2 estimate'}

    def parts(self):
        return {'system_instructions': estimate_tokens([m for m in self.request['messages'] if m['role'] == 'system']),
                'task_state': estimate_tokens({k: v for k, v in self.context.items()
                                              if k not in {'catalog', 'history', 'observations', 'tool_directory', 'tool_help', 'examples'}}),
                'tools_and_schema': estimate_tokens({'catalog': self.context.get('catalog'),
                    'wire_schema': self.request.get('response_format'), 'tool_help': self.context.get('tool_help')}),
                'observations': estimate_tokens({k: self.context.get(k) for k in ('history', 'observations')})}


class ContextManager:
    """Keep requirements and tool schemas intact, reducing optional evidence first.

    Observation reducers preserve engine-specific values. The manager owns budgets,
    ordering and diagnostics, while adapters supply their lossless projections.
    """
    def __init__(self, *, project_observations, summarize_previous):
        self.project_observations = project_observations
        self.summarize_previous = summarize_previous

    @staticmethod
    def _priority(key):
        return 100 if key in PINNED else PRIORITIES.get(key, 60)

    @staticmethod
    def _rank_observation(item, task, index):
        text = json.dumps(item, ensure_ascii=False).casefold()
        terms = set(re.findall(r'[\w/]{4,}', task.casefold()))
        relevant = sum(term in text for term in terms)
        epoch, current = item.get('mutation_epoch'), item.get('current_mutation_epoch')
        fresh = epoch is None or current is None or epoch == current
        return (fresh, relevant, index)

    def build(self, request, profile, *, before_compaction=None, after_compaction=None, disable_compaction=False):
        request = copy.deepcopy(request)
        messages = request.get('messages', [])
        try:
            context = json.loads(messages[1]['content']) if len(messages) > 1 else {}
            context = context if isinstance(context, dict) else {}
        except (ValueError, TypeError):
            context = {}
        original = copy.deepcopy(context)
        window, reserve = context_limits(profile)
        omitted = []

        def tokens():
            if len(messages) > 1 and original:
                messages[1]['content'] = json.dumps(context, ensure_ascii=False, separators=(',', ':'))
            return estimate_tokens({'messages': messages, 'response_format': request.get('response_format')})

        before = tokens()
        # Try lossless sharing before dropping evidence. If further reduction
        # is needed, work from the original tree and rebuild references last.
        shared_fits = False
        if before + reserve > window and not disable_compaction:
            if before_compaction:
                before_compaction({'estimated_input_tokens': before, 'window': window, 'reserve': reserve})
            context = deduplicate_context(context)
            shared_fits = tokens() + reserve <= window
            if not shared_fits:
                context = original
        if before + reserve > window and not disable_compaction and not shared_fits:
            for key in ('history', 'observations'):
                if key in context:
                    context[key] = self.project_observations(context[key], task=context.get('task', ''), criteria=context.get('criteria', []))
            if context.get('previous_task'):
                context['previous_task'] = self.summarize_previous(context['previous_task'])
            if context.get('stage') in {'criteria', 'playable_criteria'} and isinstance(context.get('catalog'), list):
                schema = (request.get('response_format') or {}).get('json_schema', {}).get('schema', {})
                command = schema.get('$defs', {}).get('probe_command', {})
                variants = command.get('anyOf', command.get('oneOf', []))
                typed_probes = {name for variant in variants
                                if 'arguments' in variant.get('properties', {})
                                for name in variant['properties'].get('action', {}).get('enum', [])}
                if any('play' in branch.get('properties', {}) for branch in schema.get('anyOf', [])):
                    typed_probes.add('gameplay.verify_startup')
                for probe in context['catalog']:
                    if not isinstance(probe, dict):
                        continue
                    for field in ('required_arguments', 'arguments', 'result_fields'):
                        if probe.get(field) in ([], {}):
                            probe.pop(field)
                    fields = probe.get('result_fields')
                    if fields:
                        probe.pop('description', None)
                    if isinstance(fields, dict):
                        # A child such as actors[].label already describes its
                        # enclosing object. Keep array paths for contains checks.
                        parents = {path.rpartition('.')[0] for path in fields if '.' in path}
                        for parent in parents:
                            if fields.get(parent) == 'object' and parent.endswith('[]'):
                                del fields[parent]
                    # Only drop duplicated hints when the response grammar still
                    # supplies that command's argument contract to the model.
                    if probe.get('name') in typed_probes:
                        probe.pop('arguments', None)
                        probe.pop('required_arguments', None)
                    elif isinstance(probe.get('arguments'), dict):
                        # Use the same scalar shorthand as result_fields. Retain
                        # enums, bounds and nested argument schemas verbatim.
                        for name, spec in probe['arguments'].items():
                            if isinstance(spec, dict) and set(spec) == {'type'}:
                                probe['arguments'][name] = spec['type']
                if tokens() + reserve > window:
                    # Preserve every path and its type without repeating type labels.
                    for probe in context['catalog']:
                        fields = probe.get('result_fields') if isinstance(probe, dict) else None
                        if not isinstance(fields, dict) or not all(isinstance(t, str) for t in fields.values()):
                            continue
                        grouped = {}
                        for path, kind in fields.items():
                            grouped.setdefault(kind, []).append(path)
                        if any(len(path.split()) != 1 or path.strip() != path for path in fields):
                            continue
                        grouped = {kind: ' '.join(paths) for kind, paths in grouped.items()}
                        if estimate_tokens(grouped) < estimate_tokens(fields):
                            probe['result_paths_by_type'] = grouped
                            del probe['result_fields']
            # Explicit policy protects task, fixed criteria, command schemas and identity.
            for key in sorted(context, key=self._priority):
                if tokens() + reserve <= window:
                    break
                if key in PINNED or key in {'catalog', 'available_mutations', 'inspection_tools', 'history', 'observations', 'previous_task', 'recovery', 'context_extensions'}:
                    continue
                if key == 'session_lineage' and context.get(key):
                    context[key] = {'turns': [{'task_id': t['task_id']} for t in context[key]['turns'] if 'task_id' in t],
                                    'truncated': True}
                    omitted.append('session_lineage.details')
                if key in {'memory', 'working_summary'}:
                    context[key] = {'notice': 'Historical details remain in the project archive; retrieve exact facts with recall.'}
                elif key in {'examples', 'tool_directory', 'workflow_skills', 'other_verification_tools', 'archive_references', 'existing_actor_labels', 'observed_actor_classes'}:
                    context.pop(key)
                    omitted.append(key)
            # Evict low-relevance or stale evidence only after reducing its pages.
            for key in ('history', 'observations'):
                if tokens() + reserve <= window:
                    break
                rows = context.get(key)
                if not isinstance(rows, list):
                    continue
                candidates = [(i, row) for i, row in enumerate(rows) if isinstance(row, dict)]
                ranking = sorted(candidates, key=lambda pair: self._rank_observation(pair[1], context.get('task', ''), pair[0]))
                removed = set()
                for index, _ in ranking:
                    if tokens() + reserve <= window or len(rows) - len(removed) <= 1:
                        break
                    removed.add(index)
                    context[key] = [row for i, row in enumerate(rows) if i not in removed] + [
                        {'truncated': True, 'omitted_evidence': len(removed),
                         'notice': 'Evidence omitted for budget. Full observations remain in the archive; omission is not absence.'}]
                if removed:
                    omitted.append(key + '.evidence')
        if not disable_compaction and context and not shared_fits:
            context = deduplicate_context(context)
        estimated = tokens()
        sections = []
        for key, value in context.items():
            evidence = value if key in {'history', 'observations'} and isinstance(value, list) else []
            stale = sum(isinstance(row, dict) and row.get('mutation_epoch') is not None
                        and row.get('current_mutation_epoch') is not None
                        and row['mutation_epoch'] != row['current_mutation_epoch'] for row in evidence)
            source = {'task': 'user_request', 'criteria': 'fixed_acceptance',
                      'critical_state': 'fixed_requirements', 'memory': 'project_memory',
                      'previous_task': 'task_archive', 'project_conventions': 'project_instructions',
                      'catalog': 'tool_registry', 'workflow_skills': 'built_in_skills',
                      'context_extensions': 'skills_and_hooks'}.get(key, 'unreal_observation' if evidence else 'host_state')
            sections.append({'id': key, 'source': source,
                             'priority': self._priority(key), 'pinned': key in PINNED,
                             'estimated_tokens': estimate_tokens(value), 'stale_records': stale,
                             'freshness': 'historical' if key in {'memory', 'previous_task', 'working_summary'} else
                                          ('requires_recheck' if stale else 'current_task'),
                             'digest': hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]})
        extensions = context.get('context_extensions')
        if isinstance(extensions, dict):
            for key, value in extensions.items():
                sections.append({'id': 'context_extensions.' + key,
                                 'source': 'project_skills' if key == 'skills' else 'lifecycle_hook',
                                 'priority': PRIORITIES['context_extensions'], 'pinned': False,
                                 'estimated_tokens': estimate_tokens(value), 'freshness': 'reference',
                                 'stale_records': 0})
        snapshot = ContextSnapshot(request, context, estimated, before, window, reserve, sections, omitted)
        if before + reserve > window and not disable_compaction and after_compaction:
            after_compaction(snapshot.metrics())
        if estimated + reserve > window:
            raise ContextBudgetExceeded(snapshot)
        return snapshot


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
    from .task_store import project_root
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
