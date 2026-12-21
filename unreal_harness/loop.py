"""Composition root for one bounded editor attempt."""
import copy
from contextlib import contextmanager

from . import model_loop
from .planning import prompt_plan
from .diagnostics.build_info import HOST_BUILD
from .hooks import HookError
from .instructions import read_instructions
from .tools import ToolRegistry
from .tools.unreal import dispatch
from .tools.catalog import native_catalog
from .tools.policy import before_call
from .phases import UNREAL_WORKFLOW
from .context.session import planning_context


def external_session(args):
    """Only operator CLI input may start a server. Scope it to the CLI session."""
    from contextlib import nullcontext
    if not args.mcp_config:
        return nullcontext()
    if args.single_pass or args.read_only or args.permissions not in {'review', 'auto'}:
        raise ValueError('MCP requires task mode with review or auto permissions')
    from .mcp import load
    return load(args.mcp_config)


class Runtime:
    def __init__(self, external=None, *, workflow=UNREAL_WORKFLOW):
        self.workflow = workflow
        self.context = planning_context
        self.tools = ToolRegistry(dispatch, external, discover=native_catalog, authorize=before_call)

    @contextmanager
    def bind(self, agent):
        planner = agent.planner
        bindings = dict(task_deadline=agent.deadline, trace_callback=agent._event,
                        lifecycle=agent._lifecycle, check_pause=agent._check_pause,
                        project_instructions=None, prompt_context=None,
                        context_extensions=copy.deepcopy(getattr(planner, 'context_extensions', None) or {}))
        bindings['context_extensions'].pop('skills', None)
        previous = {key: getattr(planner, key, None) for key in bindings}
        try:
            for key, value in bindings.items():
                setattr(planner, key, value)
            yield
        finally:
            for key, value in previous.items():
                setattr(planner, key, value)

    def run(self, agent, task, *, read_only, verify, root, resume, advance):
        with self.bind(agent):
            agent._event({'kind': 'host_build', **HOST_BUILD})
            if advance == 'reschedule':
                stage = prompt_plan.current_item(agent.prompt_plan)
                previous = stage.get('blockage') or {}
                if previous.get('verification_gaps') and stage.get('retry_checks'):
                    agent.verification_gaps = copy.deepcopy(previous['verification_gaps'])
                    agent.recheck_only = previous.get('phase') == 'partial_verification'
                agent.criteria = copy.deepcopy(stage.get('retry_checks', []))
                agent._event(dict(kind='stage_rescheduled', stage_id=stage['stage_id']))
            elif advance:
                prior = next(i for i in agent.prompt_plan['items'] if i.get('task_id') == agent.parent_task_id)
                agent._event(dict(kind='user_acknowledgement', evidence=prior['acknowledgement']))
            if agent.resuming:
                agent._event(dict(kind='progress_attempt_started', previous=agent.progress_guard.begin_attempt()))
            instructions = read_instructions(root, (getattr(agent.planner, "api_key", None),), system_policy=agent.system_policy,
                                             scopes=agent.run_scopes) if root and agent.instructions_enabled else None
            agent.system_policy_hash = next((x["sha256"] for x in (instructions or {}).get("layers", [])
                                            if x["kind"] == "trusted_system"), None)
            if resume and resume.get("system_policy_hash") and agent.system_policy_hash != resume["system_policy_hash"]:
                agent.system_policy_hash = resume["system_policy_hash"]
                raise ValueError("Resume requires the original --system-policy")
            agent.planner.project_instructions = instructions
            if instructions:
                agent._event({"kind": "project_instructions", "source": instructions["source"],
                             "sha256": instructions["sha256"]})
            agent._lifecycle("session_start", {"resuming": agent.resuming})
            agent._lifecycle("user_prompt_submit", {"prompt": task})
            if agent.plan_prompt and not agent.prompt_plan and not agent.resuming:
                prompt_plan.begin(agent, task, read_only, verify)
                if len(agent.prompt_plan["items"]) > 1:
                    task = agent.task = prompt_plan.current_item(agent.prompt_plan)["title"]
                read_only = agent.read_only = read_only or prompt_plan.stage_read_only(agent.prompt_plan)
            if agent.prompt_plan:
                prompt_plan.activate(agent)
                stage = prompt_plan.current_item(agent.prompt_plan)
                if stage.get('automatic_retry') and not agent.resuming and stage.get('retry_checks'):
                    agent.criteria = copy.deepcopy(stage['retry_checks'])
                    agent._event(dict(kind='dependency_changed', evidence=stage['automatic_retry']))
            agent.report = model_loop.run_model_loop(agent, task, read_only=read_only, verify=verify,
                                                     workflow=self.workflow)
            if agent.report.get('success') and agent.verification_gaps:
                # The executed checks passed. Do not mark the entire source
                # requirement verified or release dependent stages.
                agent.report.update(success=False, phase='partial_verification',
                                    execution_succeeded=True, verification_complete=False,
                                    verification_gaps=copy.deepcopy(agent.verification_gaps),
                                    error='Доступные проверки прошли. Не подтверждено: ' +
                                          ' | '.join(g['requirement'] + ' — ' + g['reason']
                                                     for g in agent.verification_gaps))
            if agent.report.get('success') and agent.prompt_plan:
                try:
                    prompt_plan.verify_stage(agent, agent.report)
                except ValueError as exc:
                    agent.report.update(success=False, phase='requirement_verification', error=str(exc))
            if agent.report.get("success"):
                try:
                    agent._lifecycle("before_completion", {"report": agent.report, "plan": agent.active_plan})
                except HookError as exc:
                    agent.report.update(success=False, phase="hooks", error=str(exc), verification_succeeded=True)
