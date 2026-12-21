"""Construct child agents from explicit configuration, without live parent state."""
import copy


def stage_executor(parent, role, model):
    """Share host authority and inference accounting, retaining separate execution state."""
    if getattr(parent, '_subagent', False):
        raise ValueError('Nested stage delegation is disabled')
    if role not in {'inspect', 'author', 'play'}:
        raise ValueError('Unknown stage role')
    from ..model_routing import worker
    from ..task_agent import TaskAgent
    planner = worker(parent.planner, model)
    if hasattr(planner, 'profile'):
        planner.profile = dict(planner.profile, worker_models=None)
    child = TaskAgent(parent.transport, planner,
                      max_steps=parent.initial_steps,
                      max_commands=None if parent.adaptive_commands else parent.initial_commands,
                      task_timeout=parent.task_timeout, hooks=parent.configured_hooks,
                      progress_callback=parent.progress_callback,
                      permissions=parent.permissions, approve=parent.approve,
                      project_instructions=parent.use_project_instructions,
                      max_inspection_rounds=parent.max_inspection_rounds,
                      system_policy=parent.system_policy, authority=parent.authority,
                      scopes=tuple(parent.scopes), auto_save=parent.auto_save,
                      review_assignments=copy.deepcopy(parent.review_assignments),
                      snapshot_reviewer=parent.snapshot_reviewer,
                      acknowledge_dirty=parent.acknowledge_dirty)
    child._subagent = True
    child.plan_prompt = parent.plan_prompt
    child.prompt_plan = copy.deepcopy(parent.prompt_plan)
    return child
