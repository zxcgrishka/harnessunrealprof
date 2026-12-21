"""Reconcile external side effects separately from native editor receipts."""
from ..security import signature


def pending(events):
    requests = {}
    for event in events:
        kind = event.get('kind')
        if kind == 'external_request':
            doc = event['document']
            requests[doc['run_id']] = doc['commands'][0]
        elif kind in {'external_response', 'external_resolution'}:
            requests.pop(event['request_id'], None)
    return requests


def reconcile(events, resolution=None):
    unknown = pending(events)
    if resolution is not None:
        ident, _, outcome = resolution.partition('=')
        if outcome not in {'applied', 'not_applied'} or ident not in unknown:
            raise ValueError('Resolution must match an outstanding external request')
        command = unknown.pop(ident)
        events.append(dict(kind='external_resolution', request_id=ident, source='operator',
                           outcome=outcome, tool=command['action'], fingerprint=signature(command)))
    if unknown:
        ident = next(iter(unknown))
        raise ValueError(f'External outcome unknown for {unknown[ident]["action"]}. Check the server '
                         f'before resume with --resolve-external {ident}=applied or {ident}=not_applied')
