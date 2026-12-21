"""Persist source requirements separately from generated implementation stages."""
import re
import copy

from ..policy import explicitly_read_only, requests_play_verification


def extract_requirements(request):
    # Keep every source clause, including qualifiers. No model paraphrase can
    # silently discard a count, destination or prohibition from the request.
    clauses = [s.strip() for s in re.split(r'[\n;,!?]+|(?<=[.!])\s+', request) if s.strip()]
    if not clauses:
        raise ValueError('A request must contain at least one requirement')
    return [{'id': f'req_{i}', 'source': clause, 'verification': 'play' if requests_play_verification(clause)
             else 'read' if explicitly_read_only(clause) else 'inspect', 'status': 'pending', 'evidence': []}
            for i, clause in enumerate(clauses, 1)]


def validate_bindings(requirements, stages):
    required = {r['id'] for r in requirements}
    selected = set()
    for stage in stages:
        ids = stage.get('covers', [])
        if not isinstance(ids, list) or not ids or any(i not in required for i in ids) or len(set(ids)) != len(ids):
            raise ValueError('Each stage must cover known requirement IDs')
        selected.update(ids)
    if selected != required:
        raise ValueError('Plan omits requirements: ' + ', '.join(sorted(required-selected)))
    for requirement in requirements:
        if requirement['verification'] == 'play' and not any(
                requirement['id'] in s['covers'] and s.get('verification') == 'play' for s in stages):
            raise ValueError('Play requirement needs an explicit Play verification stage')


def record_stage(plan, result):
    item = next((i for i in plan['items'] if i.get('task_id') == result.get('task_id')), None)
    if item is None or not result.get('success'):
        return
    checks = result.get('latest_acceptance', result.get('acceptance', []))
    if not checks or not all(c.get('success') for c in checks):
        raise ValueError('A completed stage requires successful acceptance evidence')
    if item.get('verification') == 'play':
        history = result.get('history', [])
        latest = next((i for i in range(len(history)-1, -1, -1) if history[i].get('phase') == 'acceptance'), None)
        from ..unreal.contracts.action_contract import is_mutating
        stale = latest is None or any(any(is_mutating(c) for c in h.get('document', {}).get('commands', []))
                                      for h in history[(latest or 0)+1:])
        if stale or not any(c.get('action') == 'gameplay.verify_startup' and c.get('success') is True
                            and not c.get('skipped') and not r.get('dry_run')
                            for r in history[latest].get('results', []) for c in r.get('commands', [])):
            raise ValueError('Play stage has no successful native Play evidence')
    item['requirement_evidence'] = {'task_id': result['task_id'], 'stage': item['title'],
                                  'checks': copy.deepcopy(checks)}
    for requirement in plan.get('requirements', []):
        providers = [i for i in plan['items'] if requirement['id'] in i.get('covers', [])]
        requirement['evidence'] = [i['requirement_evidence'] for i in providers if i.get('requirement_evidence')]
        if providers and all(i.get('requirement_evidence') for i in providers):
            requirement.update(status='verified', evidence=[i['requirement_evidence'] for i in providers])


def final_check(plan):
    missing = [r['id'] for r in plan.get('requirements', []) if r['status'] != 'verified']
    if missing:
        raise ValueError('Original requirements lack complete evidence: ' + ', '.join(missing))


def migrate_saved_plan(plan, load_checkpoint):
    """Recover historical acceptance without running or inferring any mutations."""
    candidate = copy.deepcopy(plan)
    candidate['requirements'] = extract_requirements(plan['task'])
    candidate['coverage_mode'] = 'bound'
    candidate['migration'] = {'version': 1, 'source': 'saved_stage_acceptance', 'gaps': []}
    ids = [r['id'] for r in candidate['requirements']]
    for item in candidate['items']:
        # Legacy titles have no trustworthy semantic binding. Preserve every
        # source obligation for the independent final review of all stage evidence.
        item['covers'] = list(ids)
        item['verification'] = 'play' if requests_play_verification(item['title']) else 'inspect'
        if item['status'] != 'verified':
            continue
        try:
            state = load_checkpoint(item.get('task_id'))
            report = state.get('report', {})
            if state.get('status') != 'completed' or report.get('success') is not True:
                raise ValueError('Referenced stage has no confirmed successful completion')
            stage = state.get('prompt_stage', state.get('task'))
            if stage != item['title']:
                raise ValueError('Referenced checkpoint belongs to a different stage')
            history = state.get('history', [])
            latest = next((i for i in range(len(history)-1, -1, -1)
                           if history[i].get('phase') == 'acceptance'), None)
            if latest is None:
                raise ValueError('Referenced stage has no acceptance results')
            from ..unreal.contracts.action_contract import is_mutating
            if any(any(is_mutating(c) for c in h.get('document', {}).get('commands', []))
                   for h in history[latest+1:] if not h.get('document', {}).get('dry_run')):
                raise ValueError('Referenced acceptance is stale after later writes')
            acceptance = history[latest]
            checks = acceptance.get('checks', [])
            if not acceptance.get('results'):
                raise ValueError('Referenced acceptance lacks native responses')
            if any(r.get('dry_run') or r.get('success') is not True or not r.get('commands')
                   or any(c.get('success') is not True or c.get('skipped') for c in r['commands'])
                   for r in acceptance['results']):
                raise ValueError('Referenced acceptance includes unconfirmed native responses')
            record_stage(candidate, dict(report, task_id=item['task_id'], history=history,
                                         latest_acceptance=checks))
            item['requirement_evidence']['provenance'] = 'historical checkpoint acceptance'
        except (ValueError, KeyError, TypeError, OSError) as exc:
            item.pop('requirement_evidence', None)
            candidate['migration']['gaps'].append({'task_id': item.get('task_id'), 'stage': item['title'],
                                                    'reason': str(exc)})
    # Bindings for later stages are only available once the full migration is
    # assembled. Recompute coverage so early recovered checks cannot certify it.
    for requirement in candidate['requirements']:
        providers = [i for i in candidate['items'] if requirement['id'] in i.get('covers', [])]
        requirement['evidence'] = [i['requirement_evidence'] for i in providers if i.get('requirement_evidence')]
        requirement['status'] = 'verified' if providers and all(i.get('requirement_evidence') for i in providers) else 'pending'
    return candidate


def requirement_sources(plan, ids=None):
    """Keep the full check history in the journal, out of routine model calls."""
    return [{k: v for k, v in requirement.items() if k != 'evidence'}
            for requirement in plan.get('requirements', [])
            if ids is None or requirement['id'] in ids]


def review_complete_request(planner, plan):
    """Independent semantic review against preserved source and native check results."""
    if plan.get('coverage_mode') != 'bound':
        return {'status': 'legacy', 'reason': 'Legacy plan has no independently bound requirements'}
    from ..unreal.contracts.action_contract import obj, arr, check
    ids = [r['id'] for r in plan['requirements']]
    schema = obj({'requirements': arr(obj({
        'id': {'enum': ids}, 'status': {'enum': ['verified', 'missing', 'uncertain']},
        'reason': {'type': 'string', 'minLength': 1, 'maxLength': 600}}, ['id', 'status', 'reason']),
        len(ids), len(ids))}, ['requirements'])
    def validate(value):
        check(value, schema, 'original_requirements', allow_refs=False)
        if sorted(r['id'] for r in value['requirements']) != sorted(ids):
            raise ValueError('Review every original requirement exactly once')
    return planner._structured(
        'Independently verify the complete original request against the recorded acceptance evidence. '
        'Review every source requirement, including each deliverable, quantity, property and restriction within it. '
        'A stage title or successful stage status alone is not evidence. Compare actual check descriptions, '
        'expected values and results. Report missing or uncertain when the checks fail to establish any requested '
        'outcome. Do not waive missing work or infer gameplay from object existence. Return requirements with '
        'id, status (verified/missing/uncertain) and a short reason in the user language.',
        {'stage': 'original_requirements', 'task': plan['task'], 'requirements': requirement_sources(plan),
         'stage_evidence': [dict(item['requirement_evidence'], covers=item['covers'])
                            for item in plan['items'] if item.get('requirement_evidence')],
         'migration': plan.get('migration')},
        schema, validate)
