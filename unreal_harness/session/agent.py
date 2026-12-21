"""Bounded observe/act/check loop with immutable task acceptance criteria."""
import copy
import json
import math
import time
import uuid
from pathlib import Path
from contextlib import nullcontext

from ..unreal.contracts.action_contract import is_mutating
from .. import trace, model
from ..loop import Runtime
from ..hooks import Hooks, HookError
from .store import load_task, recover_task, project_root, import_checkpoints
from ..memory import ProjectMemory
from ..providers.profile import DEFAULTS as PROFILE_DEFAULTS
from ..unreal.guidance import tool_help, resolve_known_help
from ..providers import PlanningFailure
from ..recovery.strategies import (RecoveryStopped, failure, revise_probe, restore_probes,
                       TERMINAL_FAILURES, recovery_domain)
from ..policy import authorize, infer_read_only, explicitly_read_only, requests_play_verification
from ..diagnostics.observability import project_observation, redact, summarize_previous_task
from ..session.projection import derive_state, strategy_key
from ..unreal.contracts.identity import command_key
from ..security.permissions import ApprovalStop, MODES
from ..verification.requirements import (requests_save,
                           pending_blueprint_compiles)
from ..unreal.contracts.identity import completed_mutations
from ..planning import work_plan
from ..tools.discovery import DiscoveryBudget
from ..recovery.progress_guard import ProgressGuard
from ..unreal.blueprint.session import graph_batch, interrupted_behavior
from ..memory.tool_memory import restore_tool_memory, tool_memory_context
from ..unreal.visual.evidence import visual_evidence, visual_review_policy, image_sharing_allowed
from .control import OperatorPause, pause_path


class DiscoveryBudgetExceeded(RuntimeError):
    pass


def compact(value, depth=0, targets=()):
    return project_observation(value, limit=60, targets=targets)


class TaskAgent:
    def __init__(self, transport, planner, *, max_steps=PROFILE_DEFAULTS['max_steps'], max_commands=None, task_timeout=300, hooks=None,
                 progress_callback=None, permissions="auto", approve=None, project_instructions=True,
                 max_inspection_rounds=6, system_policy=None, authority=None, scopes=(),
                 review_assignments=None, snapshot_reviewer=None, auto_save=False, acknowledge_dirty=None, external_tools=None):
        if (review_assignments is None) != (snapshot_reviewer is None):
            raise ValueError("Review assignments and reviewer must be configured together")
        self.review_assignments, self.snapshot_reviewer = review_assignments, snapshot_reviewer
        self.team_session = None
        self.system_policy, self.authority, self.scopes = system_policy, authority, scopes
        if type(max_inspection_rounds) is not int or not 1 <= max_inspection_rounds <= 12:
            raise ValueError("max_inspection_rounds must be between 1 and 12")
        self.max_inspection_rounds = max_inspection_rounds
        self.use_project_instructions = project_instructions
        if permissions not in MODES:
            raise ValueError("Invalid permission mode")
        self.permissions, self.approve = permissions, approve
        if type(max_steps) is not int or not 2 <= max_steps <= 30:
            raise ValueError("max_steps must be between 2 and 30")
        self.adaptive_commands = max_commands is None
        if self.adaptive_commands:
            max_commands = PROFILE_DEFAULTS['max_commands']
        if type(max_commands) is not int or not 1 <= max_commands <= 200:
            raise ValueError("max_commands must be between 1 and 200")
        if not math.isfinite(task_timeout) or task_timeout <= 0:
            raise ValueError("task_timeout must be finite and positive")
        self.external_tools = external_tools
        self.configured_hooks = hooks
        self.auto_save = auto_save
        self.acknowledge_dirty = acknowledge_dirty
        self.plan_prompt = False
        self.prompt_plan = None
        self.progress_callback = progress_callback
        self.hooks = hooks if hooks is not None else Hooks()
        self.transport, self.planner = transport, planner
        self.max_steps, self.max_commands, self.task_timeout = max_steps, max_commands, task_timeout
        self.initial_steps = max_steps
        self.initial_commands = max_commands
        self.recovery_usage = {}

    def resume(self, task_id, *, answer=None, advance=None, external_resolution=None):
        root = getattr(self.transport, "project_root", None)
        if root is None:
            raise ValueError("Resume requires a project-bound transport")
        state = load_task(root, task_id)
        from ..tools.receipts import reconcile
        reconcile(state['events'], external_resolution)
        if self.plan_prompt:
            self.prompt_plan = copy.deepcopy(state.get("prompt_plan"))
        if (self.prompt_plan and not answer and not advance and not state['report'].get('success')
                and state['report'].get('phase') not in {'audit', 'hooks'}
                and (state['report'].get('phase') == 'partial' or state['report'].get('continue_independent'))):
            from ..planning.goal_execution import restart
            stage = restart(self.prompt_plan)
            return self.run(stage['title'], _resume=state, _advance='reschedule')
        if state.get("status") == "completed" or state["report"].get("success"):
            raise ValueError("Task already completed; use ask --session for a new request")
        if advance:
            from ..planning.prompt_plan import advance_plan, current_item
            if answer or not self.plan_prompt or self.permissions not in {'review', 'auto'}:
                raise ValueError('A handoff requires an active execution plan')
            self.prompt_plan = advance_plan(state, advance)
            return self.run(current_item(self.prompt_plan)['title'], _resume=state, _advance=True)
        task = state["task"]
        if self.prompt_plan and len(self.prompt_plan["items"]) > 1:
            task = state.get("prompt_stage", task)
        if state["report"].get("phase") == "clarification":
            if not isinstance(answer, str) or not answer.strip() or len(answer) > 2000:
                raise ValueError("Answer required (1–2000 characters): " + state["report"]["question"])
            task += "\nUser clarification: " + answer.strip()
            if self.prompt_plan and explicitly_read_only(answer):
                self.prompt_plan["read_only"] = True
        elif answer is not None:
            raise ValueError("This task is not awaiting clarification")
        return self.run(task, read_only=state["read_only"], verify=state.get("verify"), _resume=state)

    def run(self, task, *, read_only=False, verify=None, session=None, _resume=None, _advance=False):
        from ..context.session import handoff
        self.prior_evidence = None
        self.procedures = []
        saved_stage = _resume
        if _advance:
            # Only policy and lineage cross a stage boundary. No old actions,
            # pending approvals, scene batches or recovery cursors are replayed.
            _resume = {k: saved_stage[k] for k in ('task_id', 'permissions', 'authority', 'instruction_scopes',
                       'skills_enabled', 'instructions_enabled', 'system_policy_hash') if k in saved_stage}
        self.skills_enabled = not getattr(self.planner, "disable_skills", False) and (_resume or {}).get("skills_enabled", True)
        self.run_scopes = tuple(self.scopes or (_resume or {}).get("instruction_scopes", ()))
        self.run_authority = self.authority
        if _resume and _resume.get("authority") is not None:
            if self.authority is not None and self.authority != _resume["authority"]:
                raise ValueError("Resume requires the original write authority")
            self.run_authority = _resume["authority"]
        self.team_session = None
        self.mode = self.permissions
        self.instructions_enabled = self.use_project_instructions and (_resume or {}).get("instructions_enabled", True)
        if _resume and _resume.get("permissions") in {"review", "plan"} and self.mode == "auto":
            self.mode = "review"
        read_only = read_only or self.mode == "read-only"
        from ..planning import prompt_plan
        inferred_read_only = (prompt_plan.stage_read_only(self.prompt_plan)
                              if self.plan_prompt and self.prompt_plan else infer_read_only(task))
        self.play_only = (bool(_resume.get("play_only")) and self.mode != "read-only" if _resume is not None and not _advance else
                          not read_only and inferred_read_only and requests_play_verification(task)
                          and not explicitly_read_only(task))
        read_only = read_only or inferred_read_only
        self.hooks = self.configured_hooks if self.configured_hooks is not None else Hooks()
        self.started = time.monotonic()
        self.deadline = self.started + self.task_timeout
        self._baseline = None
        self._acknowledged = set()
        self.max_steps = self.initial_steps
        self.max_commands = self.initial_commands
        self.progress_labels = set()
        self.scene_program = copy.deepcopy((_resume or {}).get('scene_program'))
        self.scene_reserve = 0
        self.scene_failure = (_resume or {}).get('report', {}) if self.scene_program else {}
        self.scene_world = (_resume or {}).get('scene_world')
        self._world_evidence = []
        if hasattr(self.planner, '_previous_call'):
            self.planner._previous_call = None
            self.planner._server_window = None
        self.command_count = 0
        self.prior_usage = dict((saved_stage or {}).get('goal_usage') or
                                (self.prompt_plan or {}).get('goal_usage', {}))
        self.available_actions = None
        self.runtime_schemas = None
        self.step_count = 0
        self.changed = set()
        self.runtime = Runtime(self.external_tools)
        self.loop_state = None
        self.history, self.events = [], []
        self._cursor = {}
        self._safe_history = []
        self._archived_reads = []
        self.discovery = DiscoveryBudget(self.max_steps, self.max_inspection_rounds)
        self.tool_memory = None
        self.knowledge_scope = None
        self.criteria = []
        self.criteria_source = (_resume or {}).get('criteria_source', (_resume or {}).get('report', {}).get('criteria_source', 'model'))
        self.verification_gaps = copy.deepcopy((_resume or {}).get('verification_gaps', []))
        self.recheck_only = bool(self.verification_gaps and
                                 (_resume or {}).get('report', {}).get('phase') == 'partial_verification')
        self.last_execution = None
        self.run_id = uuid.uuid4().hex
        root = getattr(self.transport, "project_root", None)
        self.audit_path = Path(root) / "Saved/HarnessTasks" / (self.run_id + ".json") if root else None
        self.pause_request = pause_path(root, self.run_id) if root else None
        self._hook_depth = 0
        self.task = task
        self.read_only, self.verify = read_only, copy.deepcopy(verify)
        self.original_input = task
        self.original_read_only = read_only
        self.parent_task_id = (_resume or {}).get("task_id") or session
        self.previous_task = None
        self.pending_proposal = None
        self.resuming = _resume is not None and not _advance
        self.interrupted_graph = None
        self.replanning = self.resuming and _resume['report'].get('phase') == 'clarification'
        self.system_policy_hash = (_resume or {}).get("system_policy_hash")
        self.active_plan = copy.deepcopy((_resume or {}).get('active_plan'))
        self.authoring_tools = None if self.replanning else (_resume or {}).get('authoring_tools')
        self.progress_guard = (ProgressGuard.from_state(_resume['authoring_progress'])
                               if _resume and _resume.get('authoring_progress') and not self.replanning
                               else ProgressGuard())
        self.attempt_start = 0
        self.compaction = copy.deepcopy((_resume or {}).get("compaction"))
        self.status = "running"
        self.persistence_ready = False
        self.report = {"success": False, "phase": "starting"}
        self.metrics_before = copy.deepcopy(getattr(self.planner, 'metrics', {}))
        self.memory = None
        self._memory_summary_approved = False
        self.recovery_count = 0
        self.recovery_usage = {}
        self.max_recoveries = getattr(self.planner, 'profile', {}).get('max_recoveries', 3)
        self.probe_overrides = {}
        self.last_observation_digest = None
        self.repeated_observations = 0
        self.observation_visits = {}
        try:
            with getattr(self.transport, "reasoning_session", getattr(self.transport, "session", nullcontext))():
                if _resume is not None or session is not None:
                    if root is None:
                        raise ValueError("Sessions require a project-bound transport")
                    saved = recover_task(root, saved_stage or load_task(root, session))
                    self.prior_evidence = handoff(saved)
                    self.tool_memory = saved.get("tool_memory")
                    if _resume is not None:
                        if self.configured_hooks is None:
                            from ..hooks import verify_saved_hooks
                            verify_saved_hooks(root, saved["task_id"], saved.get("hooks"))
                        if self.configured_hooks is None and saved.get("hooks") is not None:
                            settings = saved["hooks"]
                            if not isinstance(settings, dict) or set(settings) != {"entries", "cwd"} or not isinstance(settings["entries"], list) or (settings["cwd"] is not None and not isinstance(settings["cwd"], str)):
                                raise ValueError("Invalid checkpoint hook settings")
                            self.hooks = Hooks(settings["entries"], cwd=settings["cwd"])
                    if self.resuming:
                        self.history = copy.deepcopy(saved["history"])
                        self.events = copy.deepcopy(saved["events"])
                        self.runtime.tools.restore(self.events)
                        if saved.get('report', {}).get('phase') == 'budget':
                            self.interrupted_graph = interrupted_behavior(self.events)
                        archived = next((e['history_offset'] for e in reversed(self.events)
                                         if e.get('kind') == 'discovery_invalidated'), 0)
                        if archived and 0 < archived <= len(self.history) and self._only_discovery(self.history[:archived]):
                            self._archived_reads, self.history = self.history[:archived], self.history[archived:]
                        self.criteria = copy.deepcopy(saved["criteria"])
                        if saved.get("report", {}).get("phase") == "approval_required":
                            self.pending_proposal = copy.deepcopy(saved["report"]["proposal"]["commands"])
                        if self.replanning:
                            self.events.append({'kind': 'criteria_superseded', 'criteria': self.criteria,
                                                'reason': 'user_clarification'})
                            self.criteria = []
                            self.probe_overrides = {}
                        else:
                            self._restore_probe_overrides(saved)
                        self.previous_task = summarize_previous_task(saved.get("previous_task"))
                        for event in self.events:
                            if event.get("kind") == "unreal_response":
                                self.changed.update(event["result"].get("changed_objects", []))
                    else:
                        self.previous_task = summarize_previous_task({
                            "task_id": saved["task_id"], "task": saved["task"],
                            "changed_objects": saved.get("report", {}).get("changed_objects", []),
                            "history": saved["history"],
                        })
                if root is not None:
                    self.hooks.remember(root, self.run_id)
                    self.memory = ProjectMemory(root)
                    if self.memory.needs_import():
                        imported = import_checkpoints(root, self.memory)
                        if imported["errors"]:
                            self.events.append({"kind": "memory_import_errors", "errors": imported["errors"]})
                self.attempt_start = len(self.history)
                self.persistence_ready = True
                self.runtime.run(self, task, read_only=read_only, verify=verify, root=root,
                                 resume=_resume, advance=_advance)
        except DiscoveryBudgetExceeded as exc:
            self.report = {"success": False, "phase": "budget", "error": str(exc)}
        except OperatorPause:
            self.report = {"success": False, "phase": "paused", "error": "Paused at an operator request"}
        except ApprovalStop as exc:
            self.report = {"success": False, "phase": exc.phase, "proposal": exc.proposal,
                           "error": str(exc), "error_category": "permissions"}
        except KeyboardInterrupt:
            self.report = {'success': False, 'phase': 'cancelled', 'error': 'Task cancelled; completed operations and pending execution evidence retained', 'error_category': 'cancelled'}
        except Exception as exc:
            self.report = {"success": False, "phase": "hooks" if isinstance(exc, HookError) else "recovery" if isinstance(exc, RecoveryStopped) else "agent", "error": str(exc), "exception_type": type(exc).__name__, 'error_category': getattr(exc, 'category', getattr(exc, 'stage', 'business_invariant'))}
            if not self.persistence_ready:
                self.audit_path = None
        task = self.task
        self.status = "completed" if self.report.get("success") else "stopped"
        if self.parent_task_id:
            self.report["parent_task_id"] = self.parent_task_id
        self.report.update(task_id=self.run_id, goal_usage=self._goal_usage(), permissions=self.mode, steps=self.step_count + self.discovery_count, execution_steps=self.step_count,
                           discovery_steps=self.discovery_count, commands_submitted=self.command_count,
                           elapsed_seconds=round(time.monotonic() - self.started, 3), criteria=self.criteria,
                           history=self.history, changed_objects=sorted(self.changed), criteria_source=self.criteria_source)
        self.report.update(recovery_attempts=self.recovery_count, recovery_usage=dict(self.recovery_usage),
                           probe_overrides=copy.deepcopy(self.probe_overrides))
        self.report["visual_review"] = visual_evidence(task, self.events)
        if self.verification_gaps:
            self.report.update(verification_gaps=copy.deepcopy(self.verification_gaps), verification_complete=False)
        if hasattr(self.planner, 'ledger'):
            self.report['inference'] = self.planner.ledger.report(self.planner.profile.get('model_prices'))
        self.report['control'] = derive_state(task, self.events, self.criteria, self.report.get('phase'))
        metrics = getattr(self.planner, 'metrics', {})
        self.report['model_metrics'] = {key: value - self.metrics_before.get(key, 0) for key, value in metrics.items() if type(value) is int}
        self.report['model_metrics']['token_count_method'] = 'UTF-8 bytes / 2 estimate; usage entries are server-reported'
        self.report['model_metrics']['usage'] = metrics.get('usage', [])[len(self.metrics_before.get('usage', [])):]
        if self.changed:
            self.report["partial_changes"] = not self.report["success"]
        if self.last_execution:
            self.report.setdefault("result", self.last_execution)
        if self.audit_path:
            self.report["audit_path"] = str(self.audit_path)
        if self.persistence_ready:
            try:
                errors = []
                if not self.report.get("success") and self.report.get("phase") not in {"paused", "clarification", "approval_required", "approval_denied"}:
                    errors.extend(self._hooks("on_error", scope="task", report=self.report, best_effort=True))
                errors.extend(self._hooks("on_task_complete", report=self.report, best_effort=True))
                errors.extend(self._hooks("session_end", report=self.report, best_effort=True))
                if errors:
                    self.report["hook_errors"] = errors
                    if self.report.get("success"):
                        self.report.update(success=False, phase="hooks", error=errors[0], verification_succeeded=True)
            except (OSError, RuntimeError, ValueError) as exc:
                self.report.update(success=False, phase="hooks", error=str(exc))
        self.status = "completed" if self.report.get("success") else "stopped"
        from ..verification.requirements import acceptance_snapshot
        latest_checks, stale = acceptance_snapshot(self.history)
        self.report['acceptance_stale'] = stale
        self.report['historical_acceptance'] = latest_checks if stale else []
        self.report['latest_acceptance'] = [] if stale else latest_checks
        if stale:
            self.report.pop('acceptance', None)
        known_checks = [] if stale or 'unknown' in str(self.report.get('error', '')).lower() else latest_checks
        self.report['outcome'] = ('confirmed_success' if self.report.get('success') else 'refused' if self.report.get('error_category') == 'refusal'
                                  else 'unconfirmed' if self.report.get('phase') == 'unsupported' and not self.report.get('unsupported_verified')
                                  else 'unsupported' if self.report.get('phase') == 'unsupported'
                                  else 'partial_success' if any(c.get('success') for c in known_checks)
                                  else 'unconfirmed' if self.changed or self.report.get('phase') in {'budget', 'verify'} else 'error')
        self.report['remaining_checks'] = [c['id'] for c in self.criteria if not any(a.get('id') == c['id'] and a.get('success') for a in known_checks)]
        self.report["remaining_checks"].extend(c["id"] for c in known_checks
                                                if c.get("host_requirement") and not c["success"])
        self.report['continuation'] = ('not_required' if self.report.get('success') else 'requires_execution_reconciliation' if 'Execution status is unknown' in str(self.report.get('error', '')) else 'resume_with_inspection' if self.criteria else 'new_plan_required')
        if self.report.get("phase") == "approval_required":
            self.report.update(outcome="awaiting_approval", continuation="resume_with_review")
        elif self.report.get("phase") == "approval_denied":
            self.report.update(outcome="declined", continuation="resume_with_review")
        elif self.report.get("phase") == "paused":
            self.report.update(outcome="paused", continuation="resume_with_inspection")
        elif self.report.get("phase") == "clarification":
            self.report.update(outcome="awaiting_answer", continuation="resume_with_answer")
        self.report["elapsed_seconds"] = round(time.monotonic() - self.started, 3)
        if self.changed:
            self.report["partial_changes"] = not self.report["success"]
        try:
            if self.memory:
                self._lifecycle("memory_write", {"scope": "task_summary", "report": self.report})
                self._memory_summary_approved = True
            if self.prompt_plan:
                from ..planning.goal_execution import settle
                settle(self)
            self._persist()
            if self.memory and self._memory_summary_approved and root:
                from ..memory.procedures import learn
                import sqlite3
                try:
                    learn(project_root(root), task, self.report)
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
                    self.report['procedure_warning'] = str(exc)[:240]
        except HookError as exc:
            self.report.update(success=False, phase="hooks", error=str(exc), outcome="error")
            self.status = "stopped"
            memory, self.memory = self.memory, None
            try:
                self._persist()
            finally:
                self.memory = memory
        except OSError as exc:
            self.report.update(success=False, phase="audit", error="Cannot persist task trace: " + str(exc),
                               outcome='unconfirmed' if self.changed else 'error', continuation='new_plan_required')
            self.status = 'stopped'
            self.report.pop('continue_independent', None)
            self._memory_summary_approved = False
            if self.prompt_plan:
                for item in self.prompt_plan['items']:
                    if item.get('task_id') == self.run_id:
                        item['status'] = 'active'
                self.report['prompt_plan'] = copy.deepcopy(self.prompt_plan)
            if self.changed:
                self.report["partial_changes"] = True
            try:
                self._persist()
            except OSError as retry:
                self.report['diagnostics_error'] = str(retry)
        waiting = self.report.get("phase") in {"paused", "clarification", "approval_required", "approval_denied"}
        if self.audit_path and self.audit_path.is_file() and not waiting and (not self.report.get("success") or self.recovery_count or any(e.get("kind") == "model_validation_error" for e in self.events)):
            try:
                from ..diagnostics.replay import write_diagnostic
                state = json.loads(self.audit_path.read_text(encoding="utf-8"))
                state["report"] = self.report
                diagnostic = write_diagnostic(self.transport.project_root, state)
                self.report["diagnostics_path"] = diagnostic["path"]
                self._persist()
            except (OSError, ValueError) as exc:
                self.report["diagnostics_error"] = str(exc)
        if self.report.get('phase') in {'hooks', 'audit'}:
            self.report.pop('continue_independent', None)
        if (self.prompt_plan and not self.report.get("success") and not self.report.get('continue_independent')
                and self.report.get('phase') != 'partial'):
            for item in self.prompt_plan["items"]:
                if item.get("task_id") == self.run_id:
                    item["status"] = "active"
            self.report["prompt_plan"] = copy.deepcopy(self.prompt_plan)
        if self.prompt_plan and self.progress_callback:
            self.progress_callback({"kind": "prompt_progress", "plan": copy.deepcopy(self.prompt_plan),
                                    "task_id": self.run_id, "success": self.report.get("success", False)})
        return self.report

    def _goal_usage(self):
        return {key: self.prior_usage.get(key, 0) + value for key, value in {
            'attempts': 1, 'execution_steps': self.step_count, 'commands': self.command_count,
            'discovery': self.discovery_count, 'seconds': round(time.monotonic() - self.started, 3)}.items()}

    @property
    def discovery_count(self):
        return self.discovery.used

    def _charge_discovery(self):
        if not self.discovery.charge(self.criteria):
            raise DiscoveryBudgetExceeded("Discovery paused until new project evidence is obtained")
        status = self.discovery.view(self.criteria)
        if status['focus']:
            self._event({'kind': 'discovery_focus', **status})

    def _check_pause(self):
        if self.pause_request and self.pause_request.is_file():
            self._event({"kind": "operator_pause", "task_id": self.run_id})
            raise OperatorPause()

    def _remaining(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Task time budget exhausted")
        return remaining

    def _event(self, event):
        return trace.record(self, event)

    def _persist(self):
        return trace.persist(self)

    def _hooks(self, event, *, best_effort=False, **payload):
        return self.hooks.emit(event, redact({"task_id": self.run_id, "task": self.task,
                              "project": str(getattr(self.transport, "project_root", "")),
                              "read_only": self.read_only, "criteria": self.criteria,
                              "changed_objects": sorted(self.changed), **payload},
                              (getattr(self.planner, 'api_key', None),)),
                              record=self._event, remaining=self._remaining, best_effort=best_effort)

    def _lifecycle(self, event, payload):
        if not self.hooks.entries or self._hook_depth:
            return {}
        self._hook_depth += 1
        try:
            data = redact({"task_id": self.run_id, "task": self.task,
                           "project": str(getattr(self.transport, "project_root", "")),
                           "read_only": self.read_only, "criteria": self.criteria,
                           "changed_objects": sorted(self.changed), **copy.deepcopy(payload)},
                          (getattr(self.planner, "api_key", None),))
            result = self.hooks.dispatch(event, data, record=self._event, remaining=self._remaining)
            return redact(result, (getattr(self.planner, "api_key", None),))
        finally:
            self._hook_depth -= 1

    def _plan(self, method, task, context):
        return model.plan(self, method, task, context)

    def _probe_cost(self, probes):
        """Only the final stage owns the cost of deferred verification."""
        items = (self.prompt_plan or {}).get('items', [])
        groups = [probes]
        if not any(i['status'] in {'planned', 'blocked'} for i in items):
            groups.extend(i['deferred_checks'] for i in items if i['status'] == 'accepted_by_user')
            groups.extend(i['outcome_checks'] for i in items if i.get('needs_recheck'))
        return sum(len({command_key(p['command']) for p in group}) for group in groups)

    def _execute_probes(self, probes):
        """Share one execution across predicates, never across verification rounds."""
        cache, responses = {}, []
        for criterion in probes:
            cmd = criterion["command"]
            key = command_key(cmd)
            if key not in cache:
                cache[key] = self._submit({"commands": [cmd]}, "acceptance")
            reply = copy.deepcopy(cache[key])
            if reply.get("commands"):
                reply["commands"][0]["id"] = cmd["id"]
            responses.append(reply)
        return responses

    def _submit(self, document, phase):
        return self.runtime.tools.submit(self, document, phase)

    def _review_resume_targets(self, document):
        """Only an interactive reviewer may acknowledge an exact dirty target."""
        baseline = self._baseline
        if (self.mode != 'review' or not self.acknowledge_dirty
                or self.run_authority is not None or document.get('dry_run')
                or baseline.get('complete') is not True):
            return baseline
        from ..instructions import dirty_targets
        dirty = baseline.get('dirty_packages')
        if not isinstance(dirty, list) or not all(isinstance(p, str) for p in dirty):
            return baseline
        for path in dirty_targets(document, baseline):
            if path.startswith('/Game/') and path not in self._acknowledged:
                accepted = self.acknowledge_dirty(path) is True
                self._event({'kind': 'dirty_package_review', 'package': path, 'accepted': accepted})
                if accepted:
                    self._acknowledged.add(path)
                else:
                    break
        return dict(baseline, dirty_packages=[p for p in dirty if p not in self._acknowledged])

    @staticmethod
    def _signatures(commands):
        return [command_key(c) for c in commands if is_mutating(c)]

    @staticmethod
    def _normalize(document, available, read_only=False):
        document = authorize(document, available, read_only=read_only)
        if not document["commands"]:
            raise ValueError("Action step must contain commands")
        if len(document["commands"]) > 20:
            raise ValueError("A step is limited to 20 commands")
        if any(command["action"] not in available for command in document["commands"]):
            raise ValueError("Step uses unavailable actions")
        if read_only and any(is_mutating(command) for command in document["commands"]):
            raise ValueError("This phase permits only read-only commands")
        return document

    @staticmethod
    def _only_discovery(history):
        for entry in history:
            if entry.get('phase') not in {'research', 'reconcile', 'criteria_inspection'}:
                return False
            if any(is_mutating(c) for c in entry.get('document', {}).get('commands', [])):
                return False
        return True

    def _prior_discovery_contract(self):
        """Only unfinished discovery can be restarted without reconciling writes."""
        if not self.resuming or self.criteria or self.changed or not self.history or not self._only_discovery(self.history):
            return None
        for event in reversed(self.events):
            if event.get('kind') == 'unreal_response' and event.get('phase') == 'capabilities':
                for command in event['result'].get('commands', []):
                    if command.get('action') == 'system.capabilities' and command.get('success'):
                        return command.get('data', {}).get('contract_fingerprint')
        return None

    def _compile_targets(self, task, available, probes, *, proposed=()):
        from ..verification.requirements import forbids_save
        if (self.read_only or 'blueprint.compile' not in available or not requests_save(task, read_only=False)
                or forbids_save(task) or (self.prompt_plan and forbids_save(self.prompt_plan['task']))):
            return []
        active = next((item for item in self.active_plan['items'] if item['status'] != 'verified'), None)
        if not active or 'blueprint.compile' not in active['writes']:
            return []
        # Resume has already reconciled with the editor. A reviewable compile
        # may be the only outstanding operation from the previous attempt.
        start = 0 if self.resuming and self.mode == 'review' else self.attempt_start
        return pending_blueprint_compiles(probes, self.history[start:], proposed=proposed)

    def _finalize_blueprints(self, task, available, probes, verify):
        """Compile only requested, edited Blueprints through normal review and preflight."""
        targets = self._compile_targets(task, available, probes)
        if not targets:
            return
        completed = completed_mutations(self.events)
        commands = [{'id': f'finalize_{index}', 'action': 'blueprint.compile',
                     'arguments': {'blueprint': path, 'save': True}} for index, path in enumerate(targets)]
        commands = [c for c in commands if command_key(c) not in completed]
        reserve = self._probe_cost(probes) + len((verify or {}).get('commands', []))
        if not commands or self.command_count + 2 * len(commands) + reserve > self.max_commands:
            return
        for command in commands:
            doc = self._normalize({'commands': [command]}, available)
            work_plan.allow_batch(self.active_plan, doc['commands'])
            for dry_run, phase in ((True, 'preflight'), (False, 'action')):
                result = self._submit(dict(doc, dry_run=dry_run), phase)
                if not dry_run or not result.get('success'):
                    self.history.append({'phase': phase, 'document': doc, 'result': result})
                    self.last_execution = result
                    self._persist()
                if not result.get('success'):
                    return

    def _graph_batch(self, *args, **kwargs):
        return graph_batch(*args, **kwargs)

    def _review_placement_failure(self, document, result, verification_reserve):
        """Never retry ambiguous execution, partial batches, updates or destructive operations."""
        if (len(document['commands']) != 1 or len(result.get('commands', [])) != 1
                or result.get('execution_status') == 'unknown' or result.get('changed_objects')
                or self.recovery_usage.get('execution', 0) >= self.max_recoveries
                or self.command_count + 3 + verification_reserve > self.max_commands):
            return None
        command, reply = copy.deepcopy(document['commands'][0]), result['commands'][0]
        args = command.get('arguments', {})
        label = args.get('actor_label')
        if (command['action'] != 'level.spawn_actor' or not isinstance(label, str) or not label.strip()
                or args.get('conflict_mode', 'fail') != 'fail' or 'level' in args
                or reply.get('success') is not False or reply.get('skipped') or reply.get('changed_objects')
                or reply.get('execution_status') == 'unknown' or reply.get('id') != command['id']
                or 'level.inspect' not in self.available_actions):
            return None
        problem = failure('execution', 'Known placement failure', commands=[reply])
        self._start_recovery('execution', problem)
        inspect = {'commands': [{'id': 'verify_absence', 'action': 'level.inspect',
                                 'arguments': {'actor_label': label, 'limit': 2}}]}
        observed = self._submit(inspect, 'recovery_inspect')
        self.history.append({'phase': 'recovery_inspect', 'document': inspect, 'result': observed})
        replies = observed.get('commands', [])
        if (not observed.get('success') or len(replies) != 1 or replies[0].get('skipped')
                or replies[0].get('success') is not True):
            return None
        data = replies[0].get('data') or {}
        if data.get('actors') != [] or data.get('truncated') is not False or data.get('total') != 0:
            return None
        args['conflict_mode'] = 'fail'
        decision = self.planner.review_retry(self.task, copy.deepcopy(command), copy.deepcopy(reply), copy.deepcopy(data))
        self._event({'kind': 'placement_retry_review', 'decision': decision, 'label': label})
        if decision.get('decision') == 'stop':
            raise RecoveryStopped(decision.get('reason') or 'Placement retry declined')
        return command if decision.get('decision') == 'retry' else None

    def _clarification(self, step):
        reason = step.get("reason")
        if step.get("commands") or not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ValueError("Clarification must contain one short question and no actions")
        question = " ".join(reason.split())
        self._event({"kind": "clarification_requested", "question": question})
        return {"success": False, "phase": "clarification", "question": question}

    def _extend_steps(self, amount, scene, reason):
        profile = getattr(self.planner, 'profile', {})
        cap = profile.get('progress_step_cap', 20 if scene else 0)
        limit = min(30, cap, self.max_steps + amount)
        reserve = self._probe_cost(getattr(self, 'criteria', []))
        if self.max_steps >= limit or self.command_count + max(3, reserve + 1) > self.max_commands:
            return
        self.max_steps = limit
        self._event({'kind': 'execution_budget_extended', 'limit': limit, 'reason': reason,
                     'distinct_changes': len(self.progress_labels)})

    def _extend_command_budget(self, commands, execution_cost, verification_reserve):
        required = self.command_count + execution_cost + verification_reserve
        if not self.adaptive_commands or required <= self.max_commands or required > 200:
            return
        edits = {item for item in self.progress_labels if item[0] in {'node', 'link'}}
        targets = {item[1] for item in edits}
        # Spend earned allowance on graph work in already edited Blueprints.
        # Include the full verification reserve before submitting any part.
        for command in commands:
            blueprint = command['arguments'].get('blueprint', '').split('.', 1)[0].casefold()
            action = command['action']
            if blueprint not in targets or not (action.startswith('blueprint.graph.') or action == 'blueprint.compile'):
                return
        eligible = {command['arguments']['blueprint'].split('.', 1)[0].casefold() for command in commands}
        confirmed = sum(item[1] in eligible for item in edits)
        if required > self.initial_commands + 2 * confirmed:
            return
        previous = self.max_commands
        self.max_commands = required
        self._event(dict(kind='command_budget_extended', previous=previous, limit=required,
                         confirmed_graph_edits=confirmed, reserved_for_verification=verification_reserve))

    def _credit_progress(self, result, scene):
        if not result.get('success') or result.get('dry_run'):
            return
        identities = set()
        for item in result.get('commands', []):
            action = item.get('action')
            if (not item.get('success') or item.get('skipped')
                    or action in {'project.save', 'asset.save', 'blueprint.compile'}):
                continue
            data = item.get('data')
            if not isinstance(data, dict):
                data = {}
            for path in item.get('changed_objects', []):
                if not isinstance(path, str) or not path:
                    continue
                # Asset and package paths may alternate between commands.
                target = path.casefold()
                if ':' not in target:
                    target = target.split('.', 1)[0]
                identities.add(('object', target))
                if action == 'blueprint.graph.add_node' and isinstance(data.get('node_guid'), str) and data['node_guid']:
                    identities.add(('node', target, data['node_guid'].casefold()))
                if action == 'blueprint.graph.connect' and all(
                        isinstance(data.get(k), str) and data[k] for k in ('from', 'to')):
                    identities.add(('link', target, data['from'].casefold(), data['to'].casefold()))
        if not identities - self.progress_labels:
            return
        self.progress_labels.update(identities)
        self._extend_steps(1, scene, 'mutation')

    def _review_capture(self, task, result, commands, *, milestone=False):
        capture = result.get("viewport_capture")
        profile = getattr(self.planner, 'profile', {})
        endpoint = getattr(self.planner, 'endpoint', None)
        request = self.prompt_plan['task'] if self.prompt_plan else task
        consent = image_sharing_allowed(request, endpoint or 'http://localhost', profile)
        ready = bool(isinstance(capture, dict) and capture.get('image_path'))
        root = getattr(self.transport, "project_root", None)
        if root and ready:
            expected = project_root(root) / "Saved/HarnessAudit" / ("viewport_" + result["run_id"] + ".png")
            if Path(capture["image_path"]).resolve() != expected:
                ready = False
        policy = visual_review_policy(request, commands, profile=profile, milestone=milestone,
                                      consent=consent, image_available=ready,
                                      vision_available=hasattr(self.planner, 'review_viewport_capture'))
        if not policy['requested']:
            return
        self._event({'kind': 'visual_review_policy', 'policy': policy})
        if policy['status'] != 'ready':
            return
        prompt = task
        if self.scene_program:
            prompt += '\nEvaluate only the visible construction milestone listed in parts. Later groups may be unfinished.'
        review = self.planner.review_viewport_capture(prompt, capture, commands)
        if review is not None:
            self._event({"kind": "viewport_vlm_review", "viewport_capture": capture, "review": review})
            paths = capture.get('actor_paths', [])
            reserve = getattr(self, 'scene_reserve', 0) or len(self.criteria) + 3
            retry = (review.get('verdict') == 'uncertain' and profile.get('image_input') is True
                     and paths and len(paths) <= 200 and 'level.inspect' in self.available_actions
                     and self.command_count + 1 + reserve <= self.max_commands)
            if retry and self._remaining() >= min(30, profile.get('timeout', 300)):
                # The native capture is scoped to the same actors, with a higher
                # perpendicular view. No new writes or unconstrained camera action.
                alternate = self._submit({'commands': [{'id': 'visual_retry', 'action': 'level.inspect',
                                                         'arguments': {'limit': 1}}],
                                          'viewport_capture': {'actor_paths': paths, 'view': 1}}, 'visual_inspect')
                second = alternate.get('viewport_capture') or {}
                expected = (project_root(root) / 'Saved/HarnessAudit' /
                            ('viewport_' + alternate['run_id'] + '.png')) if root else None
                valid_path = bool(second.get('image_path') and expected and
                                  Path(second['image_path']).resolve() == expected)
                if (alternate.get('success') and valid_path and second.get('view') == 1
                        and set(second.get('actor_paths', [])) == set(paths)
                        and second.get('camera_location') != capture.get('camera_location')):
                    followup = self.planner.review_viewport_capture(prompt, second, commands)
                    if followup is not None:
                        self._event({'kind': 'viewport_vlm_review', 'viewport_capture': second, 'review': followup})
        else:
            self._event({'kind': 'visual_review_policy', 'policy': dict(policy, status='unavailable',
                         reason='No usable visual response or model image support.')})

    @staticmethod
    def _requirement_id(kind, reserved):
        identifier = "host_" + kind
        while identifier in reserved:
            identifier += "_"
        reserved.add(identifier)
        return identifier

    def _requirement_failure(self, kind, message, reserved):
        return {"id": self._requirement_id(kind, reserved), "host_requirement": kind,
                "description": message, "error": message, "success": False}

    def _working_history(self, feedback=None):
        """Bound planner input while keeping referenced reads visible across compaction."""
        offset = (self.compaction or {}).get('history_offset', 0)
        if self.resuming and self.criteria:
            # Past editor observations are leads, not evidence in a new session.
            offset = max(offset, self.attempt_start)
        referenced = (feedback or {}).get('repeated_read', {}).get('observations', [])
        extra = sorted({row['history_index'] for row in referenced if row['history_index'] < offset})
        return copy.deepcopy([self.history[i] for i in extra] + self.history[offset:])

    def _next_step(self, task, context):
        while True:
            self._check_pause()
            try:
                state = derive_state(task, self.events, self.criteria, context.get('phase'))
                context['discovery'] = self.discovery.view(self.criteria)
                context['control_state'] = {k: state[k] for k in ('basis', 'phase', 'remaining_checks', 'confirmed_changes', 'last_error', 'mutation_epoch', 'budgets_used', 'backend_revision', 'backends')}
                phase = context.get('phase', 'action')
                catalog = context['action_catalog']
                context.update(tool_memory_context(self.tool_memory, catalog, phase))
                context['known_help'].update({query: tool_help(catalog, query, phase)
                                              for query, value in state['help_cache'].items() if not value.get('name')})
                step = self._plan("next_step", task, context)
                if isinstance(step, dict) and step.get('status') == 'help':
                    query = str(step.get('help_query', '')).strip().casefold()
                    if (query in context['known_help'] and context['known_help'][query].get('name')
                            and query != (context.get('tool_help') or {}).get('name')):
                        return step
                if context.get('authoring_focus'):
                    return step
                return resolve_known_help(step, context['action_catalog'], context['known_help'], context.get('phase', 'action'), self._event)
            except PlanningFailure as exc:
                if context.get('authoring_focus') and exc.category == 'schema_validation':
                    # The provider already tried schema repair. Do not start a
                    # nested research cycle from a constrained authoring turn.
                    raise
                self._recover(context, failure(getattr(exc, 'category', 'protocol'), exc))

    def _recover_initial_read(self, context, available, phase, result):
        """Known read/preflight failures can change approach before criteria exist."""
        while not result.get('success'):
            recovery_context = {**context, 'phase': phase, 'criteria': copy.deepcopy(self.criteria),
                                'history': self._working_history(),
                                'steps_remaining': self.max_steps - self.step_count}
            inspected = self._recover(recovery_context, failure('research_execution', 'Initial project inspection failed', result=compact(result)))
            if inspected:
                return self.last_execution
            while True:
                if self.step_count >= self.max_steps:
                    raise RecoveryStopped('Step budget exhausted while repairing initial inspection')
                self.step_count += 1
                step = self._next_step(self.task, recovery_context)
                self._event({"kind": "agent_step", "index": self.step_count - 1, "step": step})
                if not isinstance(step, dict) or step.get('status') != 'help':
                    break
                self._provide_help(step, context, context['action_catalog'], phase)
                recovery_context = {**context, 'phase': phase, 'criteria': copy.deepcopy(self.criteria),
                                    'history': self._working_history(),
                                    'steps_remaining': self.max_steps - self.step_count}
            if not isinstance(step, dict) or step.get('status') != 'act':
                raise RecoveryStopped('Initial inspection recovery requires a read action')
            document = self._normalize({'commands': step.get('commands')}, available, True)
            if all(c['action'].startswith('system.') for c in document['commands']):
                raise RecoveryStopped('Recovery must inspect actual project state')
            result = self._submit(dict(document, dry_run=True), phase + '_preflight')
            if result.get('success'):
                result = self._submit(dict(document, dry_run=False), phase)
            self.history.append({'phase': phase, 'document': document, 'result': result})
        return result

    def _start_recovery(self, domain, problem):
        self.recovery_count += 1
        self.recovery_usage[domain] = self.recovery_usage.get(domain, 0) + 1
        event = dict(attempt=self.recovery_count, failure=problem, domain=domain,
                     domain_attempt=self.recovery_usage[domain], limit=self.max_recoveries)
        self._lifecycle('on_recovery', event)
        self._event(dict(kind='recovery_started', **event))

    def _recover(self, context, problem):
        """Return the successful inspection entry, or None for a non-inspection strategy."""
        from ..recovery.transitions import recovery_transition
        context['transition'] = recovery_transition(problem)
        context['session_state'] = self.runtime.context(self, context)
        if problem['category'] in TERMINAL_FAILURES:
            raise RecoveryStopped(problem['category'] + ': ' + problem['error'] + '; no additional model recovery request submitted', problem['category'])
        if not hasattr(self.planner, "recover_step"):
            raise RecoveryStopped(problem["error"])
        domain = recovery_domain(problem)
        while self.recovery_usage.get(domain, 0) < self.max_recoveries:
            self._remaining()
            self._start_recovery(domain, problem)
            recovery_context = {**context, "history": self._working_history(), "criteria": copy.deepcopy(self.criteria),
                                "probe_overrides": copy.deepcopy(self.probe_overrides), "completed_changes": sorted(self.changed),
                                "remaining_recoveries": self.max_recoveries - self.recovery_usage[domain]}
            try:
                decision = self.planner.recover_step(self.task, recovery_context, problem)
                if not isinstance(decision, dict):
                    raise ValueError("Recovery decision must be an object")
                strategy = decision.get("strategy")
                state = derive_state(self.task, self.events, self.criteria)
                key = strategy_key(decision)
                if any(e.get('kind') == 'recovery_decision' and e.get('domain', domain) == domain
                       and e.get('basis') == state['basis'] and e.get('strategy_key') == key for e in self.events):
                    self.recovery_count -= 1
                    self.recovery_usage[domain] -= 1
                    self._event({'kind': 'recovery_duplicate', 'strategy_key': key, 'basis': state['basis']})
                    raise RecoveryStopped('Recovery strategy already attempted with unchanged facts; task stopped without repeating it')
                self._event({"kind": "recovery_decision", "decision": decision, 'domain': domain,
                             'basis': state['basis'], 'strategy_key': key})
                if strategy == "stop":
                    raise RecoveryStopped(decision.get("reason") or "Recovery could not find a valid approach")
                if strategy == "help":
                    self._provide_help({"commands": [], "help_query": decision.get("help_query")}, context, context["action_catalog"], context.get("phase", "reconcile"))
                elif strategy == "inspect":
                    available = {m["name"] for m in context["action_catalog"]}
                    document = self._normalize({"commands": decision.get("commands")}, available, True)
                    if all(c["action"].startswith("system.") for c in document["commands"]):
                        raise ValueError("Recovery must inspect project evidence")
                    result = self._submit(document, "recovery_inspect")
                    inspection = {"phase": "recovery_inspect", "document": document, "result": result}
                    self.history.append(inspection)
                    if not result["success"]:
                        raise ValueError("Recovery inspection failed; choose another tool or approach")
                elif strategy == "revise_probe":
                    proposed = revise_probe(self.criteria, self.probe_overrides, decision.get("criterion_id"), decision.get("arguments"), self.task)
                    event = {"kind": "probe_revision", "criterion_id": decision["criterion_id"], "patch": decision["arguments"], "reason": decision.get("reason", "")}
                    self.probe_overrides = proposed
                    self._event(event)
                    context["probe_overrides"] = copy.deepcopy(proposed)
                elif strategy == "replan":
                    if not isinstance(decision.get("approach"), str) or not decision["approach"].strip():
                        raise ValueError("Replan needs a new approach")
                    if decision.get('next_actions'):
                        requested = decision['next_actions']
                        allowed = {m['name'] for m in context['action_catalog']}
                        if not isinstance(requested, list) or not all(isinstance(n, str) and n in allowed for n in requested):
                            raise ValueError('Replan requires available action names')
                        context['tool_help'] = {'requested_actions': list(dict.fromkeys(requested))}
                else:
                    raise ValueError("Unknown recovery strategy")
                context["recovery"] = {"failure": problem, "strategy": strategy, "approach": decision.get("approach", decision.get("reason", ""))}
                context["history"] = self._working_history()
                self.history.append({"phase": "recovery", "failure": problem, "decision": decision})
                self._persist()
                return inspection if strategy == "inspect" else None
            except (PlanningFailure, ValueError) as exc:
                self._event({"kind": "recovery_rejected", "error": str(exc)})
                problem = failure("recovery_validation", exc, previous_category=problem["category"])
        raise RecoveryStopped(f"Automatic recovery budget exhausted ({domain}): " + problem["error"])

    def _restore_probe_overrides(self, saved):
        self.probe_overrides = restore_probes(self.criteria, saved["events"], self.task, saved.get("probe_overrides"))

    def _provide_help(self, step, context, catalog, phase):
        self._charge_discovery()
        if step.get("commands") != []:
            raise ValueError("Help steps require an empty commands array")
        result = tool_help(catalog, step.get("help_query"), phase)
        query = result.get('name') or ' '.join(step['help_query'].strip().casefold().split())
        known = context.setdefault('known_help', {})
        if known.get(query) == result and context.get('tool_help') == result:
            raise RecoveryStopped('Repeated known tool contract; no additional model/recovery request submitted')
        known[query] = result
        context["tool_help"] = result
        self.tool_memory = restore_tool_memory(self.tool_memory, catalog, phase=phase,
                                               events=[{'kind': 'tool_help', 'result': result}])
        self.history.append({"phase": "tool_help", "query": step["help_query"], "result": result})
        self._event({"kind": "tool_help", "query": query, "phase": phase, "result": result})
