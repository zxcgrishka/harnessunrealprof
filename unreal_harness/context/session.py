"""Model-facing projections. No execution commands or permission decisions."""
from ..unreal.gameplay.readiness import play_guidance
from ..diagnostics.evidence import task_evidence
from ..memory.goal_memory import projection


def handoff(state):
    evidence = task_evidence(state)
    evidence['task'] = evidence['task'][:1200]
    evidence['changes'] = evidence['changes'][-5:]
    evidence['inspection_errors'] = evidence['inspection_errors'][-3:]
    evidence['checks'] = evidence['checks'][-12:]
    if evidence['last_play'] == evidence['last_failed_play']:
        evidence.pop('last_failed_play')
    return evidence


def planning_context(agent, context):
    """Derive one view for preparation, action and recovery from the live ledger."""
    plan = agent.prompt_plan or {}
    items = plan.get('items', [])
    active = next((i for i in items if i.get('task_id') == agent.run_id and i.get('status') == 'active'), {})
    phase = context.get('phase')
    state = dict(phase=phase, current_task=agent.task, original_request=plan.get('task', agent.task),
                 objective=context.get('objective'), verification=active.get('verification'),
                 remaining_stages=[i['title'][:240] for i in items if i['status'] == 'planned'][:6],
                 manual_handoffs=[i['acknowledgement'] for i in items if i['status'] == 'accepted_by_user'],
                 read_only=agent.read_only, commands_remaining=agent.max_commands-agent.command_count,
                 steps_remaining=agent.max_steps-agent.step_count)
    if plan.get('working_memory'):
        state['working_memory'] = projection(plan)
    state['blocked_stages'] = [dict(stage_id=i.get('stage_id'), title=i['title'][:240],
                                   depends_on=i.get('depends_on', []))
                               for i in items if i['status'] == 'blocked'][:12]
    if not state['blocked_stages']:
        state.pop('blocked_stages')
    if active.get('depends_on'):
        state['current_dependencies'] = active['depends_on']
    if active.get('strategy'):
        state['strategy'] = active['strategy']
    if getattr(agent, 'procedures', None):
        state['prior_methods'] = agent.procedures
    tools = getattr(getattr(agent, 'planner', None), 'observation_tools', None)
    if getattr(agent, 'history', None) and (tools or phase in {'action', 'reconcile', 'execution', 'verification'}):
        from ..unreal.state import project_state
        world = project_state(agent.history, agent.attempt_start)
        if world['conflicts']:
            state['conflicting_observations'] = world['conflicts']
        observations = tools.observe(world) if tools else []
        if observations:
            state['untrusted_tool_observations'] = observations
    reviews = []
    for event in reversed(getattr(agent, 'events', [])):
        if event.get('kind') == 'host_build':
            break
        if event.get('kind') == 'viewport_vlm_review' and isinstance(event.get('review'), dict):
            reviews.append(event['review'])
            if len(reviews) == 3:
                break
    if reviews:
        state['recent_visual_reviews'] = [dict(verdict=r.get('verdict'), reason=str(r.get('reason'))[:200])
                                          for r in reversed(reviews)]
    if agent.prior_evidence:
        state['historical'] = agent.prior_evidence
    if context.get('transition') and phase == 'reconcile':
        state['transition'] = context['transition']
    guidance = play_guidance(agent.history, context.get('criteria') or agent.criteria)
    if guidance['observed_wait_states'] or guidance['input_scenarios']:
        state['play'] = guidance
    return state
