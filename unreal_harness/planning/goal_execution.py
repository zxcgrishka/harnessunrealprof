"""Commit stage outcomes before dispatching independent work."""
import copy

from . import goal_graph
from ..memory import goal_memory
from ..recovery.strategies import effective_criteria
from ..unreal.state import targets
from ..unreal.contracts.action_contract import is_mutating
from ..verification.acceptance import evaluate_criteria


def wake_dependents(plan, item, result):
    """Revisit a blocked outcome only on new evidence about its exact resources."""
    if not result.get('success') or not result.get('latest_acceptance'):
        return
    changed = targets(result.get('changed_objects', []))
    if not changed:
        return
    for candidate in plan['items']:
        if candidate['status'] != 'blocked' or candidate.get('automatic_retry'):
            continue
        # A resource change cannot supply a missing inspection capability.
        if (candidate.get('blockage') or {}).get('phase') == 'partial_verification':
            continue
        references = targets([p['command']['arguments'] for p in candidate.get('retry_checks', [])])
        affected = sorted(references & changed)
        if not affected:
            continue
        candidate['automatic_retry'] = dict(source=item['stage_id'], resources=affected,
                                            task_id=result['task_id'])
        candidate['status'] = 'planned'


def invalidate(plan, changed):
    """Track results whose editor resources were touched by a later operation."""
    def paths(value):
        if isinstance(value, str) and value.startswith('/'):
            yield value.split('.')[0].casefold()
        elif isinstance(value, dict):
            for entry in value.values():
                yield from paths(entry)
        elif isinstance(value, (list, tuple)):
            for entry in value:
                yield from paths(entry)

    touched = set(paths(list(changed)))
    if not touched:
        return
    for item in plan['items']:
        if item['status'] != 'verified' or not item.get('outcome_checks'):
            continue
        commands = [c['command'] for c in item['outcome_checks']]
        resources = set(paths(item.get('written_objects', []))) | set(paths(commands))
        global_read = any(c['action'].startswith(('level.', 'gameplay.', 'project.')) for c in commands)
        if global_read or not resources or any(a == b or a.startswith(b + '/') or b.startswith(a + '/')
                                               for a in touched for b in resources):
            item['needs_recheck'] = True
            for req in plan.get('requirements', []):
                if req['id'] in item.get('covers', []):
                    req['status'] = 'pending'


def strategy(agent, phase, reason='', draft=None, available=()):
    """Choose one new approach per decision point within existing execution limits."""
    plan = agent.prompt_plan
    if not plan or not callable(getattr(agent.planner, 'review_strategy', None)):
        return 'blocked'
    item = next((i for i in plan['items'] if i.get('task_id') == agent.run_id), None)
    if not item:
        return 'blocked'
    reviews = item.get('reviews', {})
    key = phase
    if phase in {'execution', 'verification'}:
        progress = len(agent.progress_labels)
        previous = [r for k, r in reviews.items() if k.split(':')[0] == phase]
        if previous and (len(previous) >= 3 or progress <= max(r.get('progress', 0) for r in previous)):
            return 'blocked'
        if previous:
            key = phase + ':' + str(progress)
    if key in reviews:
        return 'blocked'
    original = draft if draft is not None else effective_criteria(agent.criteria, agent.probe_overrides)
    candidates = {i['stage_id']: i for i in plan['items'] if i['status'] == 'planned'
                  and i.get('dependencies_inferred') and not i.get('requirement_evidence')}
    options = ['accept', 'revise'] if draft is not None else ['blocked', *candidates]
    reserve = agent._probe_cost(original)
    hypotheses = {}
    if draft is None and agent.step_count < agent.max_steps and agent.command_count + reserve <= agent.max_commands:
        if agent.command_count + reserve < agent.max_commands:
            options.append('alternative')
        if original and phase == 'execution':
            options.append('verify')
            if agent.command_count + reserve < agent.max_commands:
                hypotheses = {'check:' + c['id']: c for c in original
                              if not c.get('compare_to') and not is_mutating(c['command'])}
                options.extend(hypotheses)
    if len(options) == 1:
        return 'blocked'
    context = dict(phase=phase, options=options, obstacle=reason[:800],
                   checks=[dict(id=c['id'], description=c['description'], action=c['command']['action'])
                           for c in original], available=sorted(available),
                   inferred_candidates={k: v['title'] for k, v in candidates.items()},
                   recent_errors=[str(c.get('error'))[:300] for h in agent.history[-8:]
                                  for c in (h.get('result') or {}).get('commands', [])
                                  if c.get('success') is False][-5:])
    review = agent._plan('review_strategy', agent.task, context)
    choice = review['decision']
    if choice not in options:
        raise ValueError('Strategy outside allowed transitions')
    if choice in {'alternative', 'revise'}:
        approach = ' '.join(review['approach'].split()).casefold()
        if not approach or any(' '.join(r['approach'].split()).casefold() == approach
                               for r in item.get('reviews', {}).values()):
            return 'blocked'
        item['strategy'] = review['approach']
    elif choice in candidates:
        # The edge came from legacy list ordering. Never remove declared edges.
        candidates[choice]['depends_on'] = []
        candidates[choice]['dependencies_inferred'] = False
    elif choice in hypotheses:
        # A diagnostic read cannot certify a stage or mutate the fixed predicates.
        criterion = hypotheses[choice]
        document = dict(commands=[criterion['command']])
        result = agent._submit(document, 'research')
        check = evaluate_criteria([criterion], [result])[0]
        agent.history.append(dict(phase='hypothesis', document=document, result=result, check=check))
        item['strategy'] = review['approach']
        agent._event(dict(kind='hypothesis_result', check=check))
        choice = 'alternative'
    item.setdefault('reviews', {})[key] = dict(review, progress=len(agent.progress_labels))
    agent._event(dict(kind='strategy_review', phase=phase, review=review))
    return choice


def settle(agent):
    plan, result = agent.prompt_plan, agent.report
    plan['goal_usage'] = dict(result['goal_usage'])
    item = next((i for i in plan['items'] if i.get('task_id') == agent.run_id), None)
    if not item:
        result['prompt_plan'] = copy.deepcopy(plan)
        return
    if result['success']:
        item['status'] = 'verified'
        item.pop('blockage', None)
        item.pop('retry_checks', None)
        if plan.get('graph_version'):
            wake_dependents(plan, item, result)
    elif (plan.get('graph_version') and not result.get('hook_errors') and not agent.scene_program
          and not agent.verify and not agent.play_only and agent.mode in {'review', 'auto'}):
        trial = copy.deepcopy(plan)
        target = trial['items'][plan['items'].index(item)]
        if goal_graph.defer(trial, target, result):
            ready = goal_graph.select(trial)
            if ready or item.get('blockage') or any(i['status'] == 'blocked' for i in plan['items']):
                item.update(target)
                item['retry_checks'] = effective_criteria(agent.criteria, agent.probe_overrides)
                if ready:
                    result['continue_independent'] = ready['stage_id']
    if plan.get('graph_version'):
        goal_memory.remember(plan, item, dict(result, history=agent.history[agent.attempt_start:]))
    blocked = [i for i in plan['items'] if i['status'] == 'blocked']
    if blocked and item['status'] in {'verified', 'blocked'} and not goal_graph.select(plan):
        gaps = [gap for stage in blocked for gap in stage['blockage'].get('verification_gaps', [])]
        if gaps:
            result.update(verification_complete=False, verification_gaps=copy.deepcopy(gaps))
        result.update(success=False, phase='partial', outcome='partial_success' if any(
            i['status'] == 'verified' for i in plan['items']) else 'unconfirmed',
            continuation='retry_blocked', blocked_stages=[i['stage_id'] for i in blocked],
            error='Остались заблокированные этапы — ' + ' | '.join(
                i['stage_id'] + ' ' + i['blockage']['error'][:300] for i in blocked))
        agent.status = 'stopped'
    result['prompt_plan'] = copy.deepcopy(plan)


def restart(plan):
    """Continue an interrupted dispatch or retry a blocker using fresh observations."""
    ready = goal_graph.select(plan)
    if ready is None:
        ready = next(i for i in plan['items'] if i['status'] == 'blocked')
        ready['status'] = 'active'
    return ready
