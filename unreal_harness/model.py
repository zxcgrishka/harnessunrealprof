"""Planner port shared by scripted and HTTP planners."""
def plan(agent, method, task, context):
    from .session_context import planning_context
    context['session_state'] = planning_context(agent, context)
    if (method == 'next_step' and not agent.read_only and context.get('phase') == 'action'
            and agent.run_authority is None and agent.mode in {'review', 'auto'}):
        context['session_state'].update(agent.runtime.tools.model_view())
    agent._lifecycle("before_plan", {"phase": context.get("phase"), "planning_method": method})
    result = getattr(agent.planner, method)(task, context)
    agent._lifecycle("after_plan", {"phase": context.get("phase"), "planning_method": method,
                                   "plan": result})
    return result
