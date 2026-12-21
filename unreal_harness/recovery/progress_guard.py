"""Bound authoring research by confirmed edits and acceptance evidence."""
from collections import Counter

from ..unreal.contracts.action_contract import is_mutating
from ..unreal.contracts.identity import command_key
from ..security import signature


class ProgressGuard:
    """One observation per planner step, after its actual execution if any.

    New inspection data can inform an implementation, but cannot postpone it
    indefinitely. This guard supplies planning feedback and never authorizes
    writes, certifies completion, or retries unknown executions.
    """
    VERSION = 1
    MAX_IDENTITIES = 2048

    def __init__(self, limit=6):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Progress limit must be an integer between 1 and 100')
        self.limit = limit
        self.without_progress = 0
        self.steps = 0
        self._edits = set()
        self._checks = set()
        self._repairs = set()
        self._kinds = Counter()
        self._saturated = False

    def begin_attempt(self):
        """Only inactivity is local to an attempt. Keep the durable evidence ledger."""
        previous = dict(steps_without_progress=self.without_progress, step_kinds=dict(self._kinds))
        self.without_progress = 0
        self._kinds.clear()
        return previous

    def claim_repair(self, key):
        """A diagnosis buys one decision, never credit for a mutation or a check."""
        return self._remember(self._repairs, key)

    def observe(self, step, result=None, checks=()):
        """Count a step once. Only previously unseen confirmed work resets it."""
        self.steps += 1
        self.without_progress += 1
        kind = step.get('status', 'unknown')
        if kind not in {'act', 'help', 'recall', 'finish', 'unsupported', 'clarify', 'update_plan', 'team'}:
            kind = 'unknown'
        self._kinds[kind] += 1
        return self.confirm(step, result, checks)

    def confirm(self, step, result=None, checks=()):
        """Record execution/check evidence without charging another planner step."""
        progress = False
        result = result if isinstance(result, dict) else {}
        if not result.get('dry_run'):
            returned = {row.get('id'): row for row in result.get('commands', []) if isinstance(row, dict)}
            writes = [c for c in step.get('commands', []) if is_mutating(c)]
            for command in writes:
                reply = returned.get(command.get('id'), {})
                # Top-level changed_objects cannot be attributed safely in a
                # mixed or partial batch unless this is the only mutation.
                changed = reply.get('changed_objects')
                if changed is None and len(writes) == 1 and result.get('success') is True:
                    changed = result.get('changed_objects')
                if reply.get('success') is not True or reply.get('skipped') or not changed:
                    continue
                if command['action'] in {'asset.save', 'project.save', 'blueprint.compile', 'gameplay.verify_startup'}:
                    continue
                progress |= self._remember(self._edits, command_key(command))
            for check in checks:
                if isinstance(check, dict) and check.get('success') is True and isinstance(check.get('id'), str):
                    progress |= self._remember(self._checks, signature(check['id']))
        self._reset_if(progress)
        return self.feedback()

    def confirm_segments(self, segments):
        """Track scenario prefixes separately from actual acceptance check IDs."""
        progress = False
        for key in segments:
            progress |= self._remember(self._checks, signature(['play', *key]))
        self._reset_if(progress)
        return progress

    def _reset_if(self, progress):
        if progress:
            self.without_progress = 0
            self._kinds.clear()

    def _remember(self, values, value):
        if value in values:
            return False
        if len(values) >= self.MAX_IDENTITIES:
            self._saturated = True
            return False
        values.add(value)
        return True

    def feedback(self):
        if self.without_progress < self.limit:
            return None
        return {'reason': 'Authoring steps produced no new confirmed edit or passed criterion.',
                'steps_without_progress': self.without_progress, 'limit': self.limit,
                'step_kinds': dict(self._kinds), 'identity_limit_reached': self._saturated,
                'next': 'Choose one bounded implementation objective and its available authoring contracts. '
                        'Use the existing observations. Execute and inspect that change before further broad research. '
                        'If implementation is blocked, report the exact missing capability or evidence.'}

    def export_state(self):
        return {'version': self.VERSION, 'limit': self.limit, 'without_progress': self.without_progress,
                'steps': self.steps, 'edits': sorted(self._edits), 'checks': sorted(self._checks),
                'repairs': sorted(self._repairs), 'kinds': dict(self._kinds), 'saturated': self._saturated}

    @classmethod
    def from_state(cls, state):
        if not isinstance(state, dict) or state.get('version') != cls.VERSION:
            raise ValueError('Invalid progress state version')
        guard = cls(state.get('limit'))
        for field in ('without_progress', 'steps'):
            value = state.get(field)
            if type(value) is not int or value < 0:
                raise ValueError('Invalid progress counter')
            setattr(guard, field, value)
        for name, target in (('edits', guard._edits), ('checks', guard._checks), ('repairs', guard._repairs)):
            values = state.get(name, [] if name == 'repairs' else None)
            if (not isinstance(values, list) or len(values) > cls.MAX_IDENTITIES
                    or any(not isinstance(v, str) or len(v) != 64 for v in values)):
                raise ValueError('Invalid progress identities')
            target.update(values)
        kinds = state.get('kinds')
        if (not isinstance(kinds, dict) or len(kinds) > 20
                or any(not isinstance(k, str) or len(k) > 40 or type(v) is not int or v < 0 for k, v in kinds.items())):
            raise ValueError('Invalid progress step kinds')
        guard._kinds.update(kinds)
        guard._saturated = state.get('saturated') is True
        return guard
