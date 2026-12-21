"""Decide recovery and verification transitions from execution evidence."""
import copy

from ..unreal.contracts.action_contract import is_mutating
from ..unreal.contracts.identity import command_key


def recovery_transition(problem):
    commands = problem.get('commands') or []
    unknown = problem.get('category') in {'unknown_execution', 'transport_unknown'} or any(
        c.get('execution_status') == 'unknown' for c in commands)
    return dict(state='blocked' if unknown else 'reconcile',
                may_verify=not unknown, may_write=False,
                reason='Unknown execution requires operator reconciliation' if unknown else
                       'Recovery advises the next approach. Verification uses fixed fresh probes.')


def finish_transition(history, criteria, attempt_start=0):
    """A finish request moves to verification, never directly to completion.

    Failed reads do not create uncertainty about editor writes. A failed write
    does, so refresh its fixed read-only predicates before starting Play.
    """
    uncertain = False
    for entry in history[attempt_start:]:
        document, result = entry.get('document') or {}, entry.get('result') or {}
        if not isinstance(result, dict):
            continue
        if result.get('execution_status') == 'unknown' or any(
                c.get('execution_status') == 'unknown' for c in result.get('commands', [])):
            return dict(state='blocked', reads=[], reason='Execution outcome is unknown')
        if document.get('dry_run') or result.get('dry_run') or 'preflight' in entry.get('phase', ''):
            continue
        commands = document.get('commands') or []
        if result.get('success') is False and any(is_mutating(c) for c in commands):
            uncertain = True
    reads = []
    if uncertain:
        seen = set()
        for criterion in criteria:
            command = criterion['command']
            if not is_mutating(command) and command_key(command) not in seen:
                reads.append(copy.deepcopy(command))
                seen.add(command_key(command))
        if not reads:
            return dict(state='blocked', reads=[], reason='A failed write needs read-only reconciliation before Play')
    return dict(state='verify', reads=reads, reason='Evaluate immutable predicates against fresh editor evidence')
