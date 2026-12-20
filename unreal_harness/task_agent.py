"""Bounded observe/act/check loop with immutable task acceptance criteria."""
import copy
import json
import math
import time
import uuid
from pathlib import Path
from contextlib import nullcontext

from .acceptance import validate_preparation, validate_criteria, evaluate_criteria
from .action_contract import check, validate_document, is_mutating, expand_document_recipes
from .execution import UnrealExecutionError, validate_response
from .hooks import Hooks, HookError
from .compatibility import runtime_catalog, validate_runtime_commands
from .task_store import load_task, recover_task, project_root, import_checkpoints
from .memory import ProjectMemory, now
from .model_profile import DEFAULTS as PROFILE_DEFAULTS
from .guidance import enrich_catalog, tool_help, execution_feedback, resolve_known_help
from .providers import PlanningFailure
from .protocol import observed_actor_classes
from .recovery import RecoveryStopped, failure, revise_probe, effective_criteria, restore_probes, TERMINAL_FAILURES
from .policy import authorize, read_catalog, infer_read_only, explicitly_read_only, missing_explicit_capability, requests_play_verification
from .observability import project_observation, redact, summarize_previous_task
from .control import derive_state, command_key, signature, semantic_result, strategy_key
from .build_info import HOST_BUILD
from .permissions import ApprovalStop, MODES, review_batch
from .goal_checks import goal_probes, verify_goal
from .requirements import (persistence_probes, persistence_errors, requests_save,
                           pending_blueprint_compiles, new_blueprint_save_checks)
from .control import completed_mutations
from . import work_plan
from .task_store import save_task
from .requirements import guard_writes
from .discovery import DiscoveryBudget
from .decision_review import review_evidence
from .read_progress import repeated_read_evidence
from .tool_memory import restore_tool_memory, tool_memory_context
from .plan_scope import permits_builtin_geometry
from .dimensions import validate_dimension_plan, dimension_probes, verify_dimensions
from .visual_evidence import visual_evidence, visual_review_policy, image_sharing_allowed
from .scene_program import SceneRun, readback
from .session_control import OperatorPause, pause_path
from .project_instructions import read_instructions


class DiscoveryBudgetExceeded(RuntimeError):
    pass


def compact(value, depth=0, targets=()):
    return project_observation(value, limit=60, targets=targets)


class TaskAgent:
    def __init__(self, transport, planner, *, max_steps=PROFILE_DEFAULTS['max_steps'], max_commands=80, task_timeout=300, hooks=None,
                 progress_callback=None, permissions="auto", approve=None, project_instructions=True,
                 max_inspection_rounds=6, system_policy=None, authority=None, scopes=(),
                 review_assignments=None, snapshot_reviewer=None, auto_save=False, acknowledge_dirty=None):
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
        if type(max_commands) is not int or not 1 <= max_commands <= 200:
            raise ValueError("max_commands must be between 1 and 200")
        if not math.isfinite(task_timeout) or task_timeout <= 0:
            raise ValueError("task_timeout must be finite and positive")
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

    def resume(self, task_id, *, answer=None):
        root = getattr(self.transport, "project_root", None)
        if root is None:
            raise ValueError("Resume requires a project-bound transport")
        state = load_task(root, task_id)
        if self.plan_prompt:
            self.prompt_plan = copy.deepcopy(state.get("prompt_plan"))
        if state.get("status") == "completed" or state["report"].get("success"):
            raise ValueError("Task already completed; use ask --session for a new request")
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

    def run(self, task, *, read_only=False, verify=None, session=None, _resume=None):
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
        from . import prompt_plan
        inferred_read_only = (prompt_plan.stage_read_only(self.prompt_plan)
                              if self.plan_prompt and self.prompt_plan else infer_read_only(task))
        self.play_only = (bool(_resume.get("play_only")) and self.mode != "read-only" if _resume is not None else
                          not read_only and inferred_read_only and requests_play_verification(task)
                          and not explicitly_read_only(task))
        read_only = read_only or inferred_read_only
        self.hooks = self.configured_hooks if self.configured_hooks is not None else Hooks()
        self.started = time.monotonic()
        self.deadline = self.started + self.task_timeout
        self._baseline = None
        self._acknowledged = set()
        self.max_steps = self.initial_steps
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
        self.prior_usage = dict((_resume or {}).get("goal_usage", {}))
        self.available_actions = None
        self.runtime_schemas = None
        self.step_count = 0
        self.changed = set()
        self.history, self.events = [], []
        self._cursor = {}
        self._safe_history = []
        self._archived_reads = []
        self.discovery = DiscoveryBudget(self.max_steps, self.max_inspection_rounds)
        self.tool_memory = None
        self.knowledge_scope = None
        self.criteria = []
        self.criteria_source = (_resume or {}).get('criteria_source', (_resume or {}).get('report', {}).get('criteria_source', 'model'))
        self.last_execution = None
        self.run_id = uuid.uuid4().hex
        root = getattr(self.transport, "project_root", None)
        self.audit_path = Path(root) / "Saved/HarnessTasks" / (self.run_id + ".json") if root else None
        self.pause_request = pause_path(root, self.run_id) if root else None
        previous_deadline = getattr(self.planner, "task_deadline", None)
        previous_trace = getattr(self.planner, "trace_callback", None)
        previous_instructions = getattr(self.planner, "project_instructions", None)
        previous_lifecycle = getattr(self.planner, "lifecycle", None)
        previous_pause = getattr(self.planner, "check_pause", None)
        previous_prompt = getattr(self.planner, "prompt_context", None)
        self._hook_depth = 0
        attached = False
        self.task = task
        self.read_only, self.verify = read_only, copy.deepcopy(verify)
        self.original_input = task
        self.original_read_only = read_only
        self.parent_task_id = (_resume or {}).get("task_id") or session
        self.previous_task = None
        self.pending_proposal = None
        self.resuming = _resume is not None
        self.replanning = self.resuming and _resume['report'].get('phase') == 'clarification'
        self.system_policy_hash = (_resume or {}).get("system_policy_hash")
        self.active_plan = copy.deepcopy((_resume or {}).get('active_plan'))
        self.attempt_start = 0
        self.compaction = copy.deepcopy((_resume or {}).get("compaction"))
        self.status = "running"
        self.persistence_ready = False
        self.report = {"success": False, "phase": "starting"}
        self.metrics_before = copy.deepcopy(getattr(self.planner, 'metrics', {}))
        self.memory = None
        self._memory_summary_approved = False
        self.recovery_count = 0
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
                    saved = recover_task(root, _resume or load_task(root, session))
                    self.tool_memory = saved.get("tool_memory")
                    if _resume is not None:
                        if self.configured_hooks is None:
                            from .hooks import verify_saved_hooks
                            verify_saved_hooks(root, saved["task_id"], saved.get("hooks"))
                        if self.configured_hooks is None and saved.get("hooks") is not None:
                            settings = saved["hooks"]
                            if not isinstance(settings, dict) or set(settings) != {"entries", "cwd"} or not isinstance(settings["entries"], list) or (settings["cwd"] is not None and not isinstance(settings["cwd"], str)):
                                raise ValueError("Invalid checkpoint hook settings")
                            self.hooks = Hooks(settings["entries"], cwd=settings["cwd"])
                        self.history = copy.deepcopy(saved["history"])
                        self.events = copy.deepcopy(saved["events"])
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
                self.planner.task_deadline, self.planner.trace_callback = self.deadline, self._event
                self.planner.lifecycle = self._lifecycle
                self.planner.check_pause = self._check_pause
                attached = True
                self._event({'kind': 'host_build', **HOST_BUILD})
                instructions = read_instructions(root, (getattr(self.planner, "api_key", None),), system_policy=self.system_policy,
                                                 scopes=self.run_scopes) if root and self.instructions_enabled else None
                self.system_policy_hash = next((x["sha256"] for x in (instructions or {}).get("layers", [])
                                                if x["kind"] == "trusted_system"), None)
                if _resume and _resume.get("system_policy_hash") and self.system_policy_hash != _resume["system_policy_hash"]:
                    self.system_policy_hash = _resume["system_policy_hash"]
                    raise ValueError("Resume requires the original --system-policy")
                self.planner.project_instructions = instructions
                if instructions:
                    self._event({"kind": "project_instructions", "source": instructions["source"],
                                 "sha256": instructions["sha256"]})
                self._lifecycle("session_start", {"resuming": self.resuming})
                self._lifecycle("user_prompt_submit", {"prompt": task})
                if self.plan_prompt and not self.prompt_plan and not self.resuming:
                    prompt_plan.begin(self, task, read_only, verify)
                    if len(self.prompt_plan["items"]) > 1:
                        task = self.task = self.prompt_plan["items"][0]["title"]
                    read_only = self.read_only = read_only or prompt_plan.stage_read_only(self.prompt_plan)
                if self.prompt_plan:
                    prompt_plan.activate(self)
                self.report = self._run(task, read_only=read_only, verify=verify)
                if self.report.get('success') and self.prompt_plan:
                    try:
                        prompt_plan.verify_stage(self, self.report)
                    except ValueError as exc:
                        self.report.update(success=False, phase='requirement_verification', error=str(exc))
                if self.report.get("success"):
                    try:
                        self._lifecycle("before_completion", {"report": self.report, "plan": self.active_plan})
                    except HookError as exc:
                        self.report.update(success=False, phase="hooks", error=str(exc), verification_succeeded=True)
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
        finally:
            if attached:
                self.planner.task_deadline, self.planner.trace_callback = previous_deadline, previous_trace
                self.planner.project_instructions = previous_instructions
                self.planner.lifecycle = previous_lifecycle
                self.planner.check_pause = previous_pause
                self.planner.prompt_context = previous_prompt
        self.status = "completed" if self.report.get("success") else "stopped"
        if self.parent_task_id:
            self.report["parent_task_id"] = self.parent_task_id
        self.report.update(task_id=self.run_id, goal_usage=self._goal_usage(), permissions=self.mode, steps=self.step_count + self.discovery_count, execution_steps=self.step_count,
                           discovery_steps=self.discovery_count, commands_submitted=self.command_count,
                           elapsed_seconds=round(time.monotonic() - self.started, 3), criteria=self.criteria,
                           history=self.history, changed_objects=sorted(self.changed), criteria_source=self.criteria_source)
        self.report.update(recovery_attempts=self.recovery_count, probe_overrides=copy.deepcopy(self.probe_overrides))
        self.report["visual_review"] = visual_evidence(task, self.events)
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
        from .requirements import acceptance_snapshot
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
                for item in self.prompt_plan["items"]:
                    if item.get("task_id") == self.run_id and self.report.get("success"):
                        item["status"] = "verified"
                self.report["prompt_plan"] = copy.deepcopy(self.prompt_plan)
            self._persist()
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
            if self.changed:
                self.report["partial_changes"] = True
        waiting = self.report.get("phase") in {"paused", "clarification", "approval_required", "approval_denied"}
        if self.audit_path and self.audit_path.is_file() and not waiting and (not self.report.get("success") or self.recovery_count or any(e.get("kind") == "model_validation_error" for e in self.events)):
            try:
                from .diagnostics import write_diagnostic
                state = json.loads(self.audit_path.read_text(encoding="utf-8"))
                state["report"] = self.report
                diagnostic = write_diagnostic(self.transport.project_root, state)
                self.report["diagnostics_path"] = diagnostic["path"]
                self._persist()
            except (OSError, ValueError) as exc:
                self.report["diagnostics_error"] = str(exc)
        if self.prompt_plan and not self.report.get("success"):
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
        if event.get("kind") == "model_request":
            self._check_pause()
        if event.get("kind") == "context_compaction" and len(self.history) > 4:
            boundary = len(self.history) - 4
            if boundary > (self.compaction or {}).get("history_offset", 0):
                control = derive_state(self.task, self.events, self.criteria)
                from .context import SessionCompactor
                summary = SessionCompactor().compact({
                    'task': self.task, 'task_id': self.run_id, 'events': self.events, 'history': self.history,
                    'criteria': self.criteria, 'authority': self.run_authority, 'active_plan': self.active_plan,
                    'report': control}, keep=4, previous=self.compaction)
                self.compaction = {**summary,
                    "history_offset": boundary, "archive_task_id": self.run_id, "event_count": len(self.events),
                    "outstanding_requests": list(control.get("pending_requests", [])),
                    "remaining_checks": control.get("remaining_checks", []),
                    "confirmed_changes": sorted(self.changed),
                    "plan_revision": (self.active_plan or {}).get("revision"),
                    "decisions": [{"seq": seq, "batch_id": e["batch_id"], "approved": e["approved"]}
                                  for seq, e in enumerate(self.events) if e.get("kind") == "approval_decision"][-8:],
                    "last_failure": control.get("last_error"),
                }
                event = dict(event, boundary=self.compaction)
        event = redact(event, (getattr(self.planner, 'api_key', None),))
        self.events.append({"elapsed_seconds": round(time.monotonic() - self.started, 3), "recorded_at": now(), **copy.deepcopy(event)})
        self._persist()
        if self.progress_callback:
            self.progress_callback({**copy.deepcopy(self.events[-1]), "task_id": self.run_id, "seq": len(self.events) - 1})

    def _persist(self):
        if self.audit_path and self.persistence_ready:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)

            state = {"schema_version": 1, "project": str(project_root(self.transport.project_root)),
                                            "status": self.status, "parent_task_id": self.parent_task_id, "permissions": self.mode,
                                            "instructions_enabled": self.instructions_enabled, "skills_enabled": self.skills_enabled,
                                            "authority": self.run_authority, "compaction": self.compaction,
                                            "system_policy_hash": self.system_policy_hash,
                                            "instruction_scopes": list(map(str, self.run_scopes)),
                                            "read_only": self.original_read_only, "play_only": self.play_only, "verify": self.verify,
                                            "hooks": self.hooks.settings(),
                                            "previous_task": self.previous_task, "active_plan": self.active_plan,
                                            "prompt_plan": self.prompt_plan,
                                            "tool_memory": self.tool_memory,
                                            "scene_program": self.scene_program,
                                            "scene_world": self.scene_world,
                                            "task_id": self.run_id, "task": self.original_input, "criteria": self.criteria,
                                            "prompt_stage": self.task,
                                            'criteria_source': self.criteria_source,
                                            "probe_overrides": self.probe_overrides,
                                            "history": self.history, "events": self.events, "report": self.report,
                                            "control": derive_state(self.task, self.events, self.criteria)}
            state['goal_usage'] = self._goal_usage()
            state['knowledge_scope'] = self.knowledge_scope
            secrets = (getattr(self.planner, 'api_key', None),)
            state.pop('events')
            state.pop('history')
            state = redact(state, secrets)
            history = self._archived_reads + self.history if self._archived_reads else self.history
            self._safe_history.extend(redact(history[len(self._safe_history):], secrets))
            state.update(events=self.events, history=self._safe_history)
            save_task(self.transport.project_root, state, cursor=self._cursor)
            if self.memory and not self._hook_depth and (self.status == "running" or self._memory_summary_approved):
                self.memory.save(state, incremental=True)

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
        self._lifecycle("before_plan", {"phase": context.get("phase"), "planning_method": method})
        result = getattr(self.planner, method)(task, context)
        self._lifecycle("after_plan", {"phase": context.get("phase"), "planning_method": method,
                                       "plan": result})
        return result

    def _submit(self, document, phase):
        self._check_pause()
        if self._goal_usage()['attempts'] > 32:
            raise RuntimeError("Whole-goal limit of 32 attempts reached")
        document = copy.deepcopy(document)
        document.pop("auto_save", None)
        document.pop("auto_save_owned_packages", None)
        if phase != 'visual_inspect':
            document.pop('viewport_capture', None)
        if phase == 'baseline':
            self._auto_saved_packages = set()
        document["run_id"] = uuid.uuid4().hex
        try:
            settings = getattr(self.planner, 'profile', {})
            document = authorize(document, self.available_actions,
                                 read_only=self.read_only or phase in {'research', 'research_preflight', 'reconcile', 'reconcile_preflight', 'acceptance', 'explicit_verification', 'recovery_inspect'},
                                 allow_play_verification=(not self.read_only or self.play_only)
                                 and phase in {'acceptance', 'explicit_verification'},
                                 max_mutations=settings.get('max_mutations'), max_reads=settings.get('max_reads'))
            guard_writes(self.task, document['commands'], self.history[self.attempt_start:])
            from .policy import forbids_play
            from .requirements import forbids_save
            original = self.prompt_plan['task'] if self.prompt_plan else self.task
            if (forbids_play(original) or forbids_play(self.task)) and any(
                    c['action'] == 'gameplay.verify_startup' for c in document['commands']):
                raise ValueError('The request forbids starting Play')
            no_save = forbids_save(original) or forbids_save(self.task)
            if original != self.task and forbids_save(original):
                guard_writes(original, document['commands'], self.history[self.attempt_start:])
            if self.run_authority is not None:
                from .project_instructions import validate_authority
                validate_authority(document, self.run_authority)
            validate_runtime_commands(document['commands'], self.runtime_schemas)
            if self.auto_save and not no_save and self.run_authority is None and not document.get('dry_run') and any(
                is_mutating(command) and command['action'] not in {'gameplay.verify_startup', 'level.open'}
                for command in document['commands']
            ):
                document['auto_save'] = True
                document['auto_save_owned_packages'] = sorted(getattr(self, '_auto_saved_packages', set()))
                world = (self._baseline or {}).get('world') or ''
                if world.startswith('/Temp/') and any(
                    is_mutating(command) and command['action'].startswith('level.')
                    for command in document['commands']
                ):
                    raise ValueError('Сохраните текущий уровень через Ctrl+S в Unreal и продолжите задачу через /resume.')
            if self._baseline is not None:
                from .project_instructions import validate_write_baseline
                expanded = expand_document_recipes(document)[0]
                baseline = self._review_resume_targets(expanded)
                validate_write_baseline(expanded, baseline, self.run_authority)
        except ValueError as exc:
            self._event({'kind': 'policy_rejected', 'phase': phase, 'category': 'permissions', 'error': str(exc)})
            raise
        expanded_commands = expand_document_recipes(document)[0]["commands"]
        dimension_errors = validate_dimension_plan(self.task, expanded_commands, history=self.history)
        if dimension_errors:
            self._event({"kind": "dimension_plan_rejected", "phase": phase, "errors": dimension_errors})
            raise ValueError("Independent dimension validation: " + "; ".join(dimension_errors))
        count = len(expanded_commands)
        if self.command_count + count > self.max_commands:
            raise RuntimeError("Task command budget exhausted")
        if not document.get("dry_run") and any(is_mutating(c) for c in document["commands"]):
            if self.review_assignments is not None:
                from .delegation import review_snapshot
                snapshot = {"commands": document["commands"], "criteria": self.criteria,
                            "plan": self.active_plan, "latest_observation": self.last_execution}
                snapshot = redact(snapshot, (getattr(self.planner, "api_key", None),))
                report = review_snapshot(self.task, snapshot, self.review_assignments, self.snapshot_reviewer)
                self._event({"kind": "snapshot_review", "report": report})
                if not report["success"]:
                    raise ValueError("Independent reviewers did not approve the proposed changes")
            self._lifecycle("permission_request", {"document": document, "phase": phase, "mode": self.mode})
        review_batch(document, self.criteria, self.mode, self.approve, self._event, plan=self.active_plan)
        self._hooks("before_action", document=document, phase=phase)
        self._check_pause()
        remaining = self._remaining()
        if not document.get('dry_run') and expanded_commands and expanded_commands[0]['action'] == 'gameplay.verify_startup':
            from .action_contract import play_duration
            seconds = play_duration(expanded_commands[0]['arguments'].get('steps', []))
            if (seconds > 0 and hasattr(self.transport, 'reasoning_session')
                    and seconds + 25 > min(getattr(self.transport, 'timeout', remaining), remaining)):
                raise ValueError(f'Play requires {seconds + 25:g}s including startup and shutdown. '
                                 'Reduce step durations or increase the transport and task timeouts.')
        self.command_count += count
        self._event({"kind": "unreal_request", "phase": phase, "document": document,
                     'policy': {'allowed': True, 'read_only': self.read_only, 'mutations': sum(is_mutating(c) for c in document['commands'])}})
        try:
            result = self.transport.submit(document, timeout=min(getattr(self.transport, "timeout", remaining), remaining))
            call = getattr(self.planner, '_previous_call', None)
            if call and not document.get('dry_run'):
                call[1].update(execution='succeeded' if result.get('success') else 'failed',
                               run_id=document['run_id'], commands=[{'id': c.get('id'), 'success': c.get('success'),
                               'skipped': c.get('skipped', False)} for c in result.get('commands', [])])
        except (UnrealExecutionError, OSError) as exc:
            raise RuntimeError("Execution status is unknown; task stopped without retry: " + str(exc)) from exc
        validate_response(result, document, correlation=False)
        if document.get('auto_save') and not document.get('dry_run'):
            owned = getattr(self, '_auto_saved_packages', set())
            for command in result.get('commands', []):
                if command.get('success') and not command.get('skipped'):
                    owned.update(command.get('auto_saved_packages', []))
            self._auto_saved_packages = owned
        if not document.get('dry_run') and phase not in {'capabilities', 'baseline'}:
            self.discovery.observe(result)
        if (self._baseline is not None and result['success'] and not document.get('dry_run')
                and document['commands'][0]['action'] == 'level.open'):
            self._baseline = dict(self._baseline, world=result['commands'][0]['data']['world'])
        self.changed.update(result.get("changed_objects", []))
        self._event({"kind": "unreal_response", "phase": phase, "request_id": document["run_id"], "result": result,
                     'category': None if result['success'] else 'unreal_execution'})
        if not document.get("dry_run") and phase in {"research", "reconcile", "action", "recovery_inspect"}:
            self.last_execution = copy.deepcopy(result)
        if not result["success"]:
            errors = self._hooks("on_error", scope="batch", document=document, phase=phase, result=result, best_effort=True)
            if errors:
                self._event({"kind": "hook_notification_errors", "errors": errors})
        try:
            self._hooks("after_action", document=document, phase=phase, result=result)
        except HookError:
            self.history.append({"phase": phase, "document": document, "result": result, "hook_failed": True})
            self._persist()
            raise
        return result

    def _review_resume_targets(self, document):
        """Only an interactive operator can opt into saving existing edits on resume."""
        baseline = self._baseline
        if (not self.resuming or self.mode != 'review' or not self.acknowledge_dirty
                or self.run_authority is not None or document.get('dry_run')
                or baseline.get('complete') is not True):
            return baseline
        from .requirements import _package
        dirty = baseline.get('dirty_packages')
        if not isinstance(dirty, list) or not all(isinstance(p, str) for p in dirty):
            return baseline
        prior = {_package(p) for p in self.changed}
        targets = {_package(c['arguments'].get('blueprint')) for c in document['commands']
                   if c['action'].startswith('blueprint.') and is_mutating(c)}
        for path in dirty:
            package = _package(path)
            if package and package in prior and package in targets and path not in self._acknowledged:
                accepted = self.acknowledge_dirty(path) is True
                self._event({'kind': 'dirty_package_review', 'package': path, 'accepted': accepted})
                if accepted:
                    self._acknowledged.add(path)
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
        from .requirements import forbids_save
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
        reserve = len({command_key(p['command']) for p in probes}) + len((verify or {}).get('commands', []))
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

    def _run(self, task, *, read_only, verify):
        prior_contract = self._prior_discovery_contract()
        capabilities = self._submit({"commands": [{"id": "capabilities", "action": "system.capabilities", "arguments": {}}]}, "capabilities")
        commands = capabilities.get("commands", [])
        if not capabilities.get("success") or not commands or not isinstance(commands[0].get("data"), dict):
            return {"success": False, "phase": "capabilities", "result": capabilities}
        data = commands[0]["data"]
        if prior_contract and data.get('contract_fingerprint') and prior_contract != data['contract_fingerprint']:
            # The parent checkpoint and raw Unreal events retain the old reads.
            # Do not use old capabilities to deduplicate new native inspections.
            self._event({'kind': 'discovery_invalidated', 'previous_contract': prior_contract,
                         'current_contract': data['contract_fingerprint'],
                         'history_offset': len(self._archived_reads) + len(self.history)})
            self._archived_reads.extend(self.history)
            self.history = []
            self.attempt_start = 0
            self.compaction = None
            self.tool_memory = None
        self._world_evidence = [{"result": capabilities}]
        if self.memory:
            from .context import knowledge_scope
            self.knowledge_scope = knowledge_scope(self.transport.project_root, data)
            instructions = getattr(self.planner, 'project_instructions', None)
            if self.knowledge_scope and instructions:
                for layer in instructions.get("layers", []):
                    if layer['kind'] != 'trusted_system':
                        self._event({'kind': 'project_instructions', 'source': layer['source'], 'sha256': layer['sha256'],
                                     'convention': layer['content'][:1400]})
        actions = data.get("actions")
        if not isinstance(actions, list) or not actions or any(not isinstance(name, str) for name in actions):
            raise ValueError("Capabilities must advertise a non-empty action list")
        catalog, self.runtime_schemas = runtime_catalog(data, actions, lambda: self._submit(
            {"commands": [{"id": "describe", "action": "system.describe_actions", "arguments": {}}]}, "capabilities"))
        catalog = enrich_catalog(catalog, task)
        excluded = {'level.delete_actor'}
        from .policy import forbids_play
        if forbids_play(self.prompt_plan['task'] if self.prompt_plan else task) or forbids_play(task):
            excluded.add('gameplay.verify_startup')
        if not permits_builtin_geometry(self.prompt_plan['task'] if self.prompt_plan else task):
            excluded.add('level.create_primitive')
        catalog = [meta for meta in catalog if meta['name'] not in excluded]
        if data.get("graph_bridge_available") is False:
            catalog = [meta for meta in catalog if not meta["name"].startswith(("graph.", "blueprint.graph."))]
        if read_only:
            play_tools = [meta for meta in catalog if self.play_only and meta["name"] == "gameplay.verify_startup"]
            catalog = read_catalog(catalog) + play_tools
        available = {meta["name"] for meta in catalog}
        self.available_actions = available
        from .health import task_readiness
        if hasattr(self.transport, "reasoning_session"):
            required = {c["action"] for c in (verify or {}).get("commands", [])}
            if not read_only:
                required.add("project.inspect_state")
            ready = task_readiness(self.transport.project_root, self.planner, data, required_actions=required,
                                   probe_generation=hasattr(self.planner, "probe_capabilities")
                                   and getattr(self.planner, "profile", {}).get("probe_schema", True))
            self._event({"kind": "readiness", "report": ready})
            if not ready["success"]:
                return {"success": False, "phase": "readiness", "readiness": ready, "error": "Task preflight failed"}
            if not read_only:
                from .project_instructions import baseline_document
                doc = baseline_document(task, self.run_authority)
                inventory = self._submit(doc, "baseline")
                if not inventory.get("success") or not inventory.get("commands"):
                    return {"success": False, "phase": "baseline", "error": "Could not inspect dirty packages"}
                self._baseline = inventory["commands"][0].get("data") or {}
                self._world_evidence.append({"result": inventory})
        from .skills import activate_skills
        activate_skills(self.planner, getattr(self.transport, 'project_root', None), task,
                        available, self._event, enabled=self.instructions_enabled and self.skills_enabled)
        play_requested = requests_play_verification(task) or bool(
            self.prompt_plan and any(i.get('task_id') == self.run_id and i.get('verification') == 'play'
                                    for i in self.prompt_plan['items']))
        if play_requested and "gameplay.verify_startup" not in available:
            return {"success": False, "phase": "unsupported",
                    "error": "The requested Play verification is unavailable with the current runtime or read-only policy"}
        missing = missing_explicit_capability(task, available)
        if missing:
            self._event({'kind': 'missing_capability', 'action': 'level.delete_all_actors', 'error': missing})
            return {'success': False, 'phase': 'unsupported', 'error': missing}
        if verify is not None:
            verify = authorize(verify, available, read_only=True,
                               allow_play_verification=not read_only or self.play_only)
            validate_runtime_commands(verify['commands'], self.runtime_schemas)
            if verify.get("dry_run"):
                raise ValueError("Explicit verification must execute its checks")
            if not 1 <= len(verify["commands"]) <= 20:
                raise ValueError("Explicit verification requires between 1 and 20 commands")
        if self.criteria:
            validate_criteria(self.criteria, available)
            if play_requested and not any(c["command"]["action"] == "gameplay.verify_startup" for c in self.criteria):
                raise ValueError("This checkpoint lacks the requested Play criterion. Start a new task to plan the check.")
        self.tool_memory = restore_tool_memory(self.tool_memory, catalog, events=self.events)
        context = {"capabilities": data, "action_catalog": catalog, "read_only": read_only, "play_only": self.play_only,
                   "previous_task": self.previous_task, "play_requested": play_requested}
        if hasattr(self.planner, 'prepare_fast_path'):
            self.planner._fast_recipe = None
            if not self.resuming and not self.previous_task:
                self.planner.prepare_fast_path(task, context)
        if self.memory:
            if self.parent_task_id and self.parent_task_id in self.memory.task_ids():
                context["session_lineage"] = self.memory.lineage_handoff(self.parent_task_id)
            self.memory_query = task
            self.memory_lookup = {}
            context["memory"] = self.memory.recall(task, task_id=self.parent_task_id, max_chars=1400, exclude_task_id=self.run_id)
        research_phase = "reconcile" if self.resuming else "research"
        self._remaining()
        self.step_count = 1
        while True:
            research = self._next_step(task, {**copy.deepcopy(context), "phase": research_phase, "criteria": copy.deepcopy(self.criteria),
                                                   'host_discovery': self.resuming or not any(isinstance(h.get('result'), dict) and h.get('phase') not in {'tool_help', 'memory', 'recovery'} for h in self.history),
                                                   "history": copy.deepcopy(self.history), "steps_remaining": self.max_steps - self.step_count + 1})
            self._event({"kind": "agent_step", "index": self.step_count - 1, "step": research})
            if not isinstance(research, dict) or research.get("status") != "help":
                break
            self._provide_help(research, context, catalog, research_phase)
            self._remaining()
        if not isinstance(research, dict):
            raise ValueError("Invalid research response")
        if research.get("status") == "clarify":
            return self._clarification(research)
        if research.get("status") == "unsupported" and not research.get("commands"):
            return {"success": False, "phase": "unsupported", "error": research.get("reason", "Unsupported task")}
        if research.get("status") != "act":
            raise ValueError("The first step must inspect the project")
        document = self._normalize({"commands": research.get("commands")}, available, True)
        if all(c["action"].startswith("system.") for c in document["commands"]):
            raise ValueError("Research must inspect project state")
        preflight = self._submit(dict(document, dry_run=True), research_phase + "_preflight")
        if not preflight.get("success"):
            self.history.append({'phase': research_phase + '_preflight', 'document': document, 'result': preflight})
            if not hasattr(self.planner, 'recover_step'):
                return {"success": False, "phase": "research", "result": preflight}
            observed = self._recover_initial_read(context, available, research_phase, preflight)
        else:
            observed = self._submit(dict(document, dry_run=False), research_phase)
            self.history.append({"phase": research_phase, "document": document, "result": observed})
        self.last_execution = observed
        if not observed.get("success"):
            if not hasattr(self.planner, 'recover_step'):
                return {"success": False, "phase": "research", "result": observed}
            observed = self._recover_initial_read(context, available, research_phase, observed)
        bounded_plan = None
        bounded_executed = False
        reviewed_retry = False
        scene = None
        scope = getattr(self.planner, '_resolved_capability_scope', None) or {}
        planned_layout = any(item.get('spatial') and item.get('task_id') == self.run_id
                             for item in (self.prompt_plan or {}).get('items', []))
        spatial_request = ((planned_layout or scope.get('task') == task and scope.get('spatial'))
                           and not scope.get('playable') and not play_requested
                           and hasattr(self.planner, 'prepare_spatial_plan'))
        if self.scene_program or (spatial_request and not self.criteria and not read_only and not verify
                                  and {'level.create_primitive', 'level.inspect'} <= available):
            if read_only or not {'level.create_primitive', 'level.inspect'} <= available:
                raise ValueError('Saved spatial plan requires permitted scene creation and inspection')
            save = requests_save(task, read_only=read_only)
            if save and 'project.save' not in available:
                raise ValueError('Cannot persist the scene without project.save')
            current_world = (self._baseline or {}).get('world') or data.get('editor_world')
            if self.scene_world and self.scene_world != current_world:
                raise ValueError('Open the original spatial plan world before resuming: ' + self.scene_world)
            self.scene_world = current_world
            scene = SceneRun(self, task, save, catalog)
            if self.criteria and self.criteria != scene.criteria:
                raise ValueError('Saved spatial plan conflicts with fixed criteria')
            self.criteria = validate_criteria(scene.criteria, available)
            self.criteria_source = 'spatial_plan'
            self._event({'kind': 'spatial_plan', 'groups': len(scene.items), 'batches': len(scene.batches)})
        if (not self.criteria and not self.resuming and not read_only
                and self.step_count + 2 <= self.max_steps and hasattr(self.planner, 'prepare_bounded_plan')):
            review_context = {**context, 'history': copy.deepcopy(self.history)}
            bounded_plan = self._plan("prepare_bounded_plan", task, review_context)
            if bounded_plan:
                for attempt in range(2):
                    self._remaining()
                    review = self.planner.review_bounded_plan(task, copy.deepcopy(bounded_plan), review_context)
                    approved = review['verdict'] == 'matches' and not review.get('inspection')
                    self._event({'kind': 'plan_review', 'review': review, 'approved': approved,
                                 'commands': bounded_plan, 'attempt': attempt + 1})
                    if approved:
                        break
                    reason = 'Plan does not establish the requested outcome: ' + review['reason']
                    if attempt:
                        return {'success': False, 'phase': 'plan_review', 'error': reason}
                    probe = review.get('inspection')
                    if probe:
                        probe_document = self._normalize({'commands': [probe]}, available, True)
                        seen_reads = {command_key(c) for entry in self.history
                                      if 'preflight' not in entry.get('phase', '') and entry.get('result', {}).get('success')
                                      for c in entry.get('document', {}).get('commands', [])}
                        if command_key(probe_document['commands'][0]) not in seen_reads:
                            preflight = self._submit(dict(probe_document, dry_run=True), 'recovery_inspect')
                            if preflight.get('success'):
                                inspected = self._submit(probe_document, 'recovery_inspect')
                                self.history.append({'phase': 'recovery_inspect', 'document': probe_document, 'result': inspected})
                    review_context = {**context, 'history': copy.deepcopy(self.history),
                                      'plan_revision': {'reason': review['reason'], 'rejected_commands': bounded_plan}}
                    revised = self._plan("prepare_bounded_plan", task, review_context)
                    if not revised or [command_key(c) for c in revised] == [command_key(c) for c in bounded_plan]:
                        return {'success': False, 'phase': 'plan_review', 'error': reason}
                    bounded_plan = revised
                if bounded_plan[0]['action'] == 'blueprint.create':
                    from .blueprint_plan import blueprint_criteria as compile_criteria
                    self.criteria_source = 'host_blueprint_plan'
                else:
                    from .scene_plan import scene_criteria
                    def compile_criteria(goal, commands):
                        return scene_criteria(goal, commands, history=self.history, scene_kind=getattr(self.planner, '_last_scene_kind', None))
                    self.criteria_source = 'host_scene_plan'
                self.criteria = validate_criteria(compile_criteria(task, bounded_plan), available)
                self._event({'kind': 'task_preparation', 'preparation': {'status': 'ready', 'goal': task, 'criteria': self.criteria}})
                self._persist()
        if not self.criteria:
            preparation_context = {**copy.deepcopy(context), "phase": research_phase, "criteria": [], "history": copy.deepcopy(self.history)}
            inspected = {command_key(c) for entry in ([] if self.replanning else self.history) for c in entry.get("document", {}).get("commands", [])}
            inspection_rounds = 0 if self.replanning else sum(entry.get("phase") == "criteria_inspection" for entry in self.history)
            repeated = False
            while True:
                remaining = max(0, self.max_inspection_rounds - inspection_rounds)
                preparation_context["inspection_rounds_remaining"] = remaining
                preparation_context["commands_remaining"] = self.max_commands - self.command_count
                preparation_context["repeated_inspection"] = repeated
                preparation_context['observed_actor_classes'] = sorted(observed_actor_classes(
                    [event['result'] for event in self.events if event.get('kind') == 'unreal_response']))
                try:
                    preparation = self._plan("prepare_task", task, preparation_context)
                except PlanningFailure as exc:
                    self._recover(preparation_context, failure(getattr(exc, 'category', 'criteria_protocol'), exc))
                    continue
                validate_preparation(preparation)
                self._event({"kind": "task_preparation", "preparation": preparation})
                if preparation["status"] != "inspect":
                    break
                if not remaining:
                    return {"success": False, "phase": "criteria_inspection",
                            "error": f"Planner requested more reads after {inspection_rounds} inspection rounds"}
                document = self._normalize({"commands": preparation["inspection"]}, available, True)
                fresh = []
                for command in document["commands"]:
                    key = command_key(command)
                    if key not in inspected:
                        fresh.append(command)
                        inspected.add(key)
                if not fresh:
                    if repeated:
                        return {"success": False, "phase": "criteria_inspection", "error": "Planner repeated an inspection without requesting new evidence"}
                    repeated = True
                    self._event({"kind": "inspection_repeated"})
                    continue
                repeated = False
                document["commands"] = fresh
                observed = self._submit(document, "research")
                self.history.append({"phase": "criteria_inspection", "document": document, "result": observed})
                preparation_context["history"] = copy.deepcopy(self.history)
                inspection_rounds += 1
                self._persist()
            if preparation["status"] == "clarify":
                return self._clarification(preparation)
            if preparation["status"] == "unsupported":
                return {"success": False, "phase": "unsupported", "error": preparation.get("reason") or "Task cannot be fulfilled and checked with available tools"}
            criteria = validate_criteria(preparation["criteria"], available)
            if play_requested and not any(
                    criterion["command"]["action"] == "gameplay.verify_startup" for criterion in criteria):
                raise ValueError("The requested Play test is missing from acceptance criteria")
            self.criteria = copy.deepcopy(criteria)
            self.criteria_source = 'host_recipe' if getattr(self.planner, '_fast_recipe', None) is not None else 'model'
            from .fast_path import coverage_errors
            missing = coverage_errors(task, self.criteria, self.history)
            if missing:
                raise ValueError('; '.join(missing))
            self._persist()
        validate_runtime_commands([criterion['command'] for criterion in effective_criteria(self.criteria, self.probe_overrides)],
                                  self.runtime_schemas)
        phase = "action"
        write_actions = {m["name"] for m in catalog if m.get("mutates") or m.get("mutating")}
        if scene:
            self.active_plan = work_plan.publish(self.criteria, write_actions, self.active_plan,
                reason='Spatial layout', milestones=scene.items)
            scene.advance(self)
            self._event({'kind': 'plan_published', 'plan': self.active_plan})
        elif not self.active_plan or self.replanning or work_plan.refresh_default(self.active_plan, write_actions):
            self.active_plan = work_plan.publish(self.criteria, write_actions, self.active_plan,
                reason="User clarification" if self.replanning else "Fixed acceptance criteria")
            self._event({"kind": "plan_published", "plan": self.active_plan})
        mutations = completed_mutations(self.events)
        requested_evidence = None
        edited_since_check = False
        best_passed = 0
        decision_feedback = None
        reviewed_stops = set()
        redirected_reads = set()
        final_proof = False
        budget_reason = "Execution step budget exhausted"
        while self.step_count < self.max_steps or final_proof:
            if len(self.history) - (self.compaction or {}).get('history_offset', 0) >= 16:
                self._event({'kind': 'context_compaction', 'reason': 'session_history'})
            index = self.step_count
            if not final_proof:
                self.step_count = index + 1
            self._remaining()
            context["phase"] = phase
            if self.memory:
                if self.knowledge_scope and self.instructions_enabled:
                    context["project_knowledge"] = self.memory.knowledge(self.knowledge_scope)
                context["working_summary"] = self.memory.handoff(self.run_id)
                context["memory"] = self.memory.recall(self.memory_query, task_id=self.parent_task_id,
                                                       max_chars=1400 if self.memory_query == task else 2200, exclude_task_id=self.run_id, **self.memory_lookup)
            step_context = {**context, "phase": phase, "criteria": copy.deepcopy(self.criteria),
                            'confirmed_changes': sorted(self.changed),
                            'archive_references': [{'task_id': self.run_id, 'memory_event_seq': seq, 'phase': e.get('phase'),
                                                    'memory_field': 'result', 'memory_archive': True}
                                                   for seq, e in list(enumerate(self.events))[-30:] if e.get('kind') == 'unreal_response'][-4:],
                            "probe_overrides": copy.deepcopy(self.probe_overrides),
                            "execution_feedback": execution_feedback(self.history, self.last_execution),
                            "history": copy.deepcopy(self.history[(self.compaction or {}).get("history_offset", 0):]), "steps_remaining": self.max_steps - index,
                            "commands_remaining": self.max_commands - self.command_count, "seconds_remaining": round(self._remaining(), 2)}
            if self.compaction:
                step_context["compaction"] = copy.deepcopy(self.compaction)
            step_context['active_plan'] = copy.deepcopy(self.active_plan)
            if self.review_assignments is not None and phase == "action":
                from .delegation import TeamSession
                if self.team_session is None:
                    self.team_session = TeamSession(self.review_assignments, self.snapshot_reviewer)
                step_context['team_enabled'] = True
                step_context['team_roster'] = copy.deepcopy(self.review_assignments)

            if decision_feedback:
                step_context['decision_feedback'] = decision_feedback
            if requested_evidence is not None:
                step_context['requested_evidence'] = requested_evidence
                requested_evidence = None
            if scene and not final_proof:
                step = scene.next_step(self)
            elif final_proof:
                step = {'status': 'finish', 'commands': [], 'reason': budget_reason + '. Run reserved host verification.'}
                self._event({'kind': 'reserved_verification', 'commands_remaining': self.max_commands - self.command_count})
            elif self.play_only:
                step = {'status': 'finish', 'commands': [], 'reason': 'Run isolated Play verification'}
            elif bounded_plan:
                step = ({'status': 'finish', 'commands': [], 'reason': 'Verify bounded plan'}
                        if bounded_executed else {'status': 'act', 'commands': bounded_plan, 'reason': 'Execute bounded plan'})
            else:
                if self.pending_proposal:
                    step_context["pending_proposal"] = self.pending_proposal
                    self.pending_proposal = None
                step = self._next_step(task, step_context)
            context.update({key: step_context[key] for key in ("recovery", "tool_help") if key in step_context})
            if not isinstance(step, dict) or step.get("status") not in {"act", "finish", "unsupported", "recall", "help", "clarify", "update_plan", "team"} or not isinstance(step.get("commands"), list):
                raise ValueError("Invalid next-step response")
            self._event({"kind": "agent_step", "index": index, "step": step})
            if step["status"] != "act" and step["commands"]:
                raise ValueError("Only act steps may contain commands")
            if step["status"] in {"help", "recall"}:
                self.step_count -= 1
            if step["status"] == "team":
                if phase != "action" or self.team_session is None:
                    raise ValueError("Team operations are unavailable")
                snapshot = redact({'criteria': self.criteria, 'plan': self.active_plan,
                                   'latest_observation': self.last_execution},
                                  (getattr(self.planner, 'api_key', None),))
                operation = step['operation']
                result = self.team_session.dispatch(operation, worker_id=step['worker_id'] if operation != 'merge' else None,
                                                    task=task, snapshot=snapshot, message=step['message'], timeout=min(30, self._remaining()))
                context['team_result'] = {'operation': operation, 'result': copy.deepcopy(result)}
                self.history.append({'phase': 'team', 'operation': operation, 'result': result})
                self._event({'kind': 'team_operation', 'operation': operation, 'result': result})
                continue
            if step["status"] == "update_plan":
                if phase != "action":
                    raise ValueError("Inspect before revising the plan")
                additions = step.get("additional_criteria", [])
                if any(is_mutating(c["command"]) for c in additions):
                    raise ValueError("New criteria require read-only probes")
                combined = validate_criteria(self.criteria + additions, available)
                validate_runtime_commands([c["command"] for c in additions], self.runtime_schemas)
                self.active_plan = work_plan.publish(combined, write_actions, self.active_plan,
                    reason=step["reason"], milestones=step["milestones"])
                self.criteria = copy.deepcopy(combined)
                self._event({"kind": "plan_published", "plan": self.active_plan, "additional_criteria": additions})
                continue
            if step["status"] == "clarify":
                return self._clarification(step)
            if step["status"] == "unsupported":
                if (phase == 'action' and not (read_only or scene or bounded_plan or self.play_only)
                        and self.step_count < self.max_steps and len(reviewed_stops) < 2):
                    facts = review_evidence(effective_criteria(self.criteria, self.probe_overrides),
                                            self.history[self.attempt_start:], catalog)
                    if facts and facts['related_actions'] and signature(facts) not in reviewed_stops:
                        reviewed_stops.add(signature(facts))
                        decision_feedback = dict(facts, proposed_stop=step.get('reason', '')[:500])
                        self._event({'kind': 'decision_review', 'reason': 'unsupported', 'evidence': facts})
                        continue
                return {"success": False, "phase": "unsupported", "error": step.get("reason", "Task is unsupported")}
            if step["status"] == "help":
                self._provide_help(step, context, catalog, phase)
                continue
            if step["status"] == "recall":
                self._charge_discovery()
                query = step.get("memory_query")
                if self.memory is None or not isinstance(query, str) or not query.strip() or len(query) > 500:
                    raise ValueError("Memory recall requires a project and a query of 1-500 characters")
                lookup = {key: step[source] for source, key in (("memory_field", "field"), ("memory_event_seq", "event_seq"),
                          ("memory_archive", "archive"), ("memory_offset", "offset"),
                          ("memory_before_seq", "before_seq"), ("memory_kind", "kind")) if source in step}
                recalled = self.memory.recall(query, task_id=self.parent_task_id, max_chars=2200, exclude_task_id=self.run_id, **lookup)
                self.memory_query = query
                self.memory_lookup = lookup
                context["memory"] = recalled
                requested_evidence = recalled
                self.history.append({"phase": "memory", "query": query, "result": recalled})
                self._event({"kind": "memory_recall", "query": query, "result": recalled})
                continue
            if step["status"] == "finish":
                decision_feedback = None
                if phase in {"research", "reconcile"}:
                    raise ValueError("Research/reconciliation must execute reads before finish")
                probes = effective_criteria(self.criteria, self.probe_overrides)
                disk_checks = persistence_probes(task, self.history, read_only=read_only)
                dimension_checks = dimension_probes(task, history=self.history)
                disk_count = len(disk_checks)
                disk_checks = [*disk_checks, *goal_probes(task), *dimension_checks]
                reserved = {c["id"] for c in probes}
                for probe in disk_checks:
                    while probe["id"] in reserved:
                        probe["id"] += "_"
                    reserved.add(probe["id"])
                probes = [*probes, *disk_checks]
                if not scene and not bounded_plan and not self.play_only:
                    self._finalize_blueprints(task, available, probes, verify)
                    mutations = completed_mutations(self.events)
                self._lifecycle("before_verification", {"probes": probes})
                cached_probes = {}
                responses = []
                for criterion in probes:
                    cmd = criterion["command"]
                    key = command_key(cmd)
                    if key not in cached_probes:
                        cached_probes[key] = self._submit({"commands": [cmd]}, "acceptance")
                    reply = copy.deepcopy(cached_probes[key])
                    if reply.get("commands"):
                        reply["commands"][0]["id"] = cmd["id"]
                    responses.append(reply)
                checks = evaluate_criteria(probes, responses)
                if scene:
                    try:
                        evidence = []
                        actors = readback(self.scene_program, responses, evidence=evidence)
                        review = self._plan('review_spatial_plan', task, {
                            'phase': 'as_built', 'constraints_verified': self.scene_program['constraints'],
                            'verification': evidence, 'save_requested': requests_save(task, read_only=read_only),
                            'actors': [{k: a[k] for k in ('label', 'primitive', 'location', 'rotation',
                                       'scale', 'color', 'material', 'collision', 'hidden') if k in a} for a in actors]})
                        self._event({'kind': 'spatial_outcome', 'review': review, 'verification': evidence})
                        if review['verdict'] != 'matches':
                            raise ValueError(review['reason'])
                        checks.append({'id': 'host_spatial', 'success': True, 'description': review['reason']})
                    except ValueError as exc:
                        checks.append(self._requirement_failure('spatial', str(exc), reserved))
                for check_result in checks[len(self.criteria):len(self.criteria) + disk_count]:
                    check_result["host_requirement"] = "persistence"
                checks.extend(verify_goal(task, responses, self.history, program=self.scene_program))
                checks.extend(verify_dimensions(task, responses[-len(dimension_checks):] if dimension_checks else [], history=self.history))
                for error in persistence_errors(task, self.history, read_only=read_only):
                    checks.append(self._requirement_failure("save", error, reserved))
                visual = visual_evidence(task, self.events)
                if visual["required"]:
                    if visual["status"] != "passed":
                        checks.append(self._requirement_failure("visual", visual["reason"], reserved))
                    else:
                        checks.append({"id": self._requirement_id("visual", reserved), "host_requirement": "visual",
                                       "description": visual["reason"], "success": True})
                if requests_save(task, read_only=read_only) and (self.changed or disk_count or completed_mutations(self.events)) and all(c['success'] for c in checks):
                    from .reopen import verify_saved_state
                    report = verify_saved_state(getattr(self.transport, 'project_root', None) or '',
                        [p for p in probes if not is_mutating(p['command'])], self._world_evidence + self.history, timeout=self._remaining())
                    if report['success']:
                        if scene:
                            try:
                                report['spatial_verification'] = []
                                readback(self.scene_program, [{'success': True, 'commands': [c]}
                                         for c in report['result']['commands']], phase='reopened',
                                         evidence=report['spatial_verification'])
                            except ValueError as exc:
                                report['checks'].append(self._requirement_failure('spatial_disk', str(exc), reserved))
                        extra = verify_goal(task, [report['result']], self.history, program=self.scene_program)
                        extra.extend(verify_dimensions(task, [report['result']], history=self.history))
                        report['success'] = all(c['success'] for c in extra + report['checks'])
                        report['checks'].extend(extra)
                    self._event({'kind': 'reopen_verification', 'report': report})
                    checks.append({'id': self._requirement_id('reopen', reserved), 'host_requirement': 'persistence',
                                   'success': report['success'], 'description': report.get('error', 'Recheck saved state in a fresh Editor')})
                entry = {"phase": "acceptance", "checks": checks, "results": responses,
                         'probes': [copy.deepcopy(c['command']) for c in probes]}
                self.history.append(entry)
                self.active_plan = work_plan.record_checks(self.active_plan, checks, len(self.events))
                if not all(c["success"] for c in checks) and all(i["status"] == "verified" for i in self.active_plan["items"]):
                    self.active_plan["items"][-1]["status"] = "active"
                self._event({"kind": "plan_progress", "plan": self.active_plan, "checks": checks})
                self._event({'kind': 'verification', 'checks': checks})
                self._lifecycle("after_verification", {"checks": checks})
                self._persist()
                if final_proof and not (scene and not scene.batches and not scene.save):
                    extra = None
                    if verify and all(c['success'] for c in checks):
                        extra = self._submit(dict(verify, dry_run=False), 'explicit_verification')
                        self.history.append({'phase': 'explicit_verification', 'result': extra})
                    return {"success": False, "phase": "budget", "acceptance": checks, "reserved_explicit": extra,
                            "error": budget_reason + ". Host checks recorded, planner completion still outstanding."}
                if scene and not all(c['success'] for c in checks):
                    return {'success': False, 'phase': 'verify', 'acceptance': checks,
                            'error': 'Spatial verification failed: ' + '; '.join(
                                c.get('description', c['id']) for c in checks if not c['success'])}
                if visual["required"] and visual["status"] != "passed":
                    if (visual["status"] == "failed" and index + 1 < self.max_steps
                            and hasattr(self.planner, "recover_step")):
                        bounded_plan = None
                        context["visual_correction"] = True
                        self._recover(context, failure("verification", visual["reason"], checks=checks))
                        continue
                    return {"success": False, "phase": "visual_verification", "error": visual["reason"],
                            "acceptance": checks}
                if all(item["success"] for item in checks):
                    extra = None
                    if verify is not None:
                        extra = self._submit(verify, "explicit_verification")
                        self.history.append({"phase": "explicit_verification", "result": extra})
                        if not extra.get("success") or any(c.get("skipped") or not c.get("success") for c in extra.get("commands", [])):
                            if verify["commands"][0]["action"] == "gameplay.verify_startup":
                                return {"success": False, "phase": "explicit_verification",
                                        "error": "Explicit Play verification did not pass", "result": extra,
                                        "acceptance": checks}
                            if not hasattr(self.planner, "recover_step") or index + 1 >= self.max_steps:
                                return {"success": False, "phase": "explicit_verification", "result": extra,
                                        "error": "Explicit verification did not pass", "acceptance": checks}
                            bounded_plan = None
                            self.active_plan["items"][-1]["status"] = "active"
                            self._recover(context, failure("verification", "Explicit verification failed", checks=checks))
                            continue
                    result = {"success": True, "phase": "verify", "acceptance": checks, "read_only": read_only,
                              "execution_succeeded": True, "verification": {"success": True, "results": responses}}
                    if extra is not None:
                        result["verification"]["explicit"] = extra
                    if read_only:
                        result["result"] = {"success": True, "commands": [c for response in responses for c in response.get("commands", [])]}
                    return result
                if bounded_plan and hasattr(self.planner, "recover_step") and index + 1 < self.max_steps:
                    bounded_plan = None
                if bounded_plan or self.play_only:
                    reason = 'Play verification did not pass' if self.play_only else 'Plan read-back did not match'
                    return {'success': False, 'phase': 'verify', 'error': reason, 'acceptance': checks}
                phase = "action"
                passed = sum(1 for c in checks if c.get('success') and not c.get('host_requirement'))
                improved = edited_since_check and passed > best_passed
                best_passed = max(best_passed, passed)
                edited_since_check = False
                if improved:
                    # The next action receives the failed IDs through execution_feedback.
                    # Keep recovery attempts for stalled checks and execution failures.
                    self._extend_steps(2, scene, 'verification')
                    continue
                if index + 1 < self.max_steps and hasattr(self.planner, "recover_step"):
                    self._recover(context, failure("verification", "Fixed acceptance checks did not pass", checks=checks))
                continue
            try:
                document = self._normalize({"commands": step["commands"]}, available, read_only or phase in {"research", "reconcile"})
                settings = getattr(self.planner, 'profile', {})
                document = authorize(document, available, read_only=read_only or phase == 'reconcile',
                                     max_mutations=settings.get('max_mutations'), max_reads=settings.get('max_reads'))
                if phase in {"research", "reconcile"} and all(c["action"].startswith("system.") for c in document["commands"]):
                    raise ValueError("Research must inspect project state, not only system capabilities")
                guard_writes(task, document["commands"], self.history[self.attempt_start:])
                signatures = self._signatures(document["commands"])
                duplicate = next((c for c in document['commands'] if is_mutating(c)
                                  and command_key(c) in mutations), None)
                if duplicate:
                    raise ValueError("Repeated identical mutation blocked; inspect state and revise the step: "
                                     + duplicate['id'] + " (" + duplicate['action'] + ")")
                work_plan.allow_batch(self.active_plan, document["commands"])
            except ValueError as exc:
                if bounded_plan or scene:
                    return {'success': False, 'phase': 'preflight', 'error': str(exc)}
                if not hasattr(self.planner, "recover_step"):
                    raise
                self._recover(context, failure("plan_validation", exc))
                phase = "reconcile"
                continue
            if not (signatures or bounded_plan or scene or read_only) and self.step_count < self.max_steps:
                recent = self.history[self.attempt_start:]
                repeated = repeated_read_evidence(document['commands'], recent, phase=phase)
                if repeated:
                    key = signature(sorted(command_key(c) for c in document['commands']))
                    if (key in redirected_reads or repeated['confirmed_repeat']) and hasattr(self.planner, 'recover_step'):
                        decision_feedback = None
                        self._recover(context, failure('stagnation', repeated['reason']))
                    else:
                        redirected_reads.add(key)
                        facts = review_evidence(effective_criteria(self.criteria, self.probe_overrides), recent, catalog)
                        decision_feedback = dict(facts or {}, repeated_read=repeated)
                        self._event({'kind': 'decision_review', 'reason': 'repeated_read', 'evidence': decision_feedback})
                    continue
            decision_feedback = None
            if signatures:
                redirected_reads.clear()
            # Reserve enough commands for the real submission before starting preflight.
            verification_reserve = 0
            expanded_commands = expand_document_recipes(document)[0]['commands']
            if signatures or self.changed:
                probes = effective_criteria(self.criteria, self.probe_overrides)
                disk_probes = persistence_probes(task, self.history, read_only=read_only)
                probes += goal_probes(task) + disk_probes + dimension_probes(task, document['commands'], self.history)
                verification_reserve = len({command_key(p["command"]) for p in probes}) + len((verify or {}).get("commands", []))
                if not scene and not bounded_plan and not self.play_only:
                    verification_reserve += 2 * len(self._compile_targets(
                        task, available, probes, proposed=expanded_commands))
                if requests_save(task, read_only=read_only):
                    verification_reserve += new_blueprint_save_checks(expanded_commands, disk_probes)
                    verification_reserve += sum(c['action'] in {'blueprint.create', 'blueprint.widget.create', 'material.create', 'material_instance.create',
                                                               'asset.create', 'asset.duplicate', 'material_instance.set_parameters'}
                                                or c['action'] == 'level.open' and 'template' in c['arguments']
                                                for c in expanded_commands)
                    verification_reserve += len({signature({k: c['arguments'].get(k)
                                                            for k in ('color', 'metallic', 'roughness')})
                                                 for c in document['commands']
                                                 if c['action'] == 'level.create_primitive' and 'color' in c['arguments']})
            expanded_count = len(expanded_commands)
            needs_preflight = bool(bounded_plan or scene or any(
                is_mutating(c) or c['action'] == 'backend.operation' or c['action'].startswith('gameplay.')
                for c in expanded_commands))
            execution_cost = expanded_count * (2 if needs_preflight else 1)
            if self.command_count + execution_cost + verification_reserve > self.max_commands:
                remaining = self.max_commands - self.command_count
                budget_reason = (f"Task command budget exhausted ({self.command_count}/{self.max_commands} used, "
                                 f"{execution_cost} needed for execution including any preflight, "
                                 f"{verification_reserve} reserved for verification)")
                # Do not execute a partial proposal. Only finalize earlier
                # approved edits and inspect the resulting state.
                if self.changed and phase == 'action' and not scene and self.criteria:
                    current = (effective_criteria(self.criteria, self.probe_overrides) +
                               goal_probes(task) + persistence_probes(task, self.history, read_only=read_only) +
                               dimension_probes(task, history=self.history))
                    cost = len({command_key(p['command']) for p in current})
                    if (0 < cost <= remaining and not verify
                            and not any(is_mutating(p['command']) for p in current)):
                        final_proof = True
                        continue
                return {'success': False, 'phase': 'budget', 'error': budget_reason}
            # Native execution validates the same document. For observations,
            # a separate dry run adds no facts and consumes the command budget.
            preflight = self._submit(dict(document, dry_run=True), "preflight") if needs_preflight else None
            if preflight is not None and not preflight.get("success"):
                self.history.append({"phase": "preflight", "document": document, "result": preflight})
                self._persist()
                if scene:
                    return {'success': False, 'phase': 'preflight', 'error': 'Spatial preflight failed', 'result': preflight}
                if bounded_plan and hasattr(self.planner, "recover_step") and index + 1 < self.max_steps:
                    bounded_plan = None
                if bounded_plan:
                    err = '; '.join(c.get('error', '') for c in preflight.get('commands', []) if c.get('error')) or 'Bounded plan preflight failed'
                    return {'success': False, 'phase': 'preflight', 'error': err, 'result': preflight}
                phase = 'reconcile'
                context['phase'] = phase
                if index + 1 < self.max_steps and hasattr(self.planner, "recover_step"):
                    if self._recover(context, failure("preflight", "Plan was rejected before execution; no commands were executed")):
                        phase = 'action'
                continue
            result = self._submit(dict(document, dry_run=False), phase)
            mutations = completed_mutations(self.events)
            if signatures:
                self.last_observation_digest = None
                self.repeated_observations = 0
                self.observation_visits.clear()
            self.last_execution = result
            self.history.append({"phase": phase, "document": document, "result": result})
            self._persist()
            if (bounded_plan and not reviewed_retry and not result.get('success')
                    and index + 1 < self.max_steps and hasattr(self.planner, 'review_retry')):
                retry = self._review_placement_failure(document, result, verification_reserve)
                if retry:
                    reviewed_retry = True
                    bounded_plan = [retry]
                    continue
            if bounded_plan and not result.get('success') and hasattr(self.planner, 'recover_step') and index + 1 < self.max_steps:
                bounded_plan = None
            if bounded_plan:
                if not result.get('success') or any(c.get('skipped') for c in result['commands']):
                    err = '; '.join(c.get('error', '') for c in result.get('commands', []) if c.get('error')) or 'Bounded plan execution failed'
                    return {'success': False, 'phase': 'action', 'error': err, 'result': result}
                bounded_executed = True
            if scene and (not result.get('success') or any(c.get('skipped') for c in result['commands'])):
                return {'success': False, 'phase': 'action', 'error': 'Scene batch incomplete', 'result': result}
            if result.get("success") and signatures:
                edited_since_check = True
                milestone = bool(bounded_plan or (scene and scene.batches and scene.batches[0][2]))
                if scene:
                    scene.confirm(self)
                self._review_capture(task, result, document["commands"], milestone=milestone)
                if scene and visual_evidence(task, self.events)['status'] == 'failed':
                    return {'success': False, 'phase': 'visual_verification',
                            'error': visual_evidence(task, self.events)['reason']}
                self._credit_progress(result, scene)
            phase = "action" if result.get("success") else "reconcile"
            final_proof = bool(self.step_count >= self.max_steps and phase == "action"
                               and (signatures or (edited_since_check and self.criteria
                                    and not any(is_mutating(c['command']) for c in self.criteria))))
            context["phase"] = phase
            if not result.get("success") and index + 1 < self.max_steps and hasattr(self.planner, "recover_step"):
                failed_commands = [{k: v for k, v in c.items() if k in {"id", "action", "success", "error", "error_code", "changed_objects"}} for c in result["commands"] if not c.get("success")]
                if self._recover(context, failure("execution", "Known Unreal command failure", commands=failed_commands)):
                    phase = "action"
            elif all(not is_mutating(c) for c in document["commands"]):
                evidence = {'commands': [command_key(c) for c in document['commands']], 'result': semantic_result(result)}
                digest = signature(evidence)
                self.observation_visits[digest] = self.observation_visits.get(digest, 0) + 1
                self.repeated_observations = self.observation_visits[digest]
                self.last_observation_digest = digest
                if self.repeated_observations >= 2 and index + 1 < self.max_steps and hasattr(self.planner, "recover_step"):
                    self._recover(context, failure("stagnation", "Repeated identical read produced no new evidence"))
        return {"success": False, "phase": "budget", "error": "Step budget exhausted before task acceptance passed"}

    def _review_placement_failure(self, document, result, verification_reserve):
        """Never retry ambiguous execution, partial batches, updates or destructive operations."""
        if (len(document['commands']) != 1 or len(result.get('commands', [])) != 1
                or result.get('execution_status') == 'unknown' or result.get('changed_objects')
                or self.recovery_count >= self.max_recoveries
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
        self.recovery_count += 1
        self._lifecycle('on_recovery', {'attempt': self.recovery_count, 'failure': problem})
        self._event({'kind': 'recovery_started', 'attempt': self.recovery_count, 'failure': problem})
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
        if self.max_steps >= limit or self.command_count + 3 > self.max_commands:
            return
        self.max_steps = limit
        self._event({'kind': 'execution_budget_extended', 'limit': limit, 'reason': reason,
                     'distinct_changes': len(self.progress_labels)})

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
                return resolve_known_help(step, context['action_catalog'], context['known_help'], context.get('phase', 'action'), self._event)
            except PlanningFailure as exc:
                self._recover(context, failure(getattr(exc, 'category', 'protocol'), exc))

    def _recover_initial_read(self, context, available, phase, result):
        """Known read/preflight failures can change approach before criteria exist."""
        while not result.get('success'):
            recovery_context = {**context, 'phase': phase, 'criteria': copy.deepcopy(self.criteria),
                                'history': copy.deepcopy(self.history),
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
                                    'history': copy.deepcopy(self.history),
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

    def _recover(self, context, problem):
        if problem['category'] in TERMINAL_FAILURES:
            raise RecoveryStopped(problem['category'] + ': ' + problem['error'] + '; no additional model recovery request submitted', problem['category'])
        if not hasattr(self.planner, "recover_step"):
            raise RecoveryStopped(problem["error"])
        while self.recovery_count < self.max_recoveries:
            self._remaining()
            self.recovery_count += 1
            self._lifecycle("on_recovery", {"attempt": self.recovery_count, "failure": problem})
            self._event({"kind": "recovery_started", "attempt": self.recovery_count, "failure": problem})
            recovery_context = {**context, "history": copy.deepcopy(self.history), "criteria": copy.deepcopy(self.criteria),
                                "probe_overrides": copy.deepcopy(self.probe_overrides), "completed_changes": sorted(self.changed),
                                "remaining_recoveries": self.max_recoveries - self.recovery_count}
            try:
                decision = self.planner.recover_step(self.task, recovery_context, problem)
                if not isinstance(decision, dict):
                    raise ValueError("Recovery decision must be an object")
                strategy = decision.get("strategy")
                state = derive_state(self.task, self.events, self.criteria)
                key = strategy_key(decision)
                if any(e.get('kind') == 'recovery_decision' and e.get('basis') == state['basis'] and e.get('strategy_key') == key for e in self.events):
                    self.recovery_count -= 1
                    self._event({'kind': 'recovery_duplicate', 'strategy_key': key, 'basis': state['basis']})
                    raise RecoveryStopped('Recovery strategy already attempted with unchanged facts; task stopped without repeating it')
                self._event({"kind": "recovery_decision", "decision": decision, 'basis': state['basis'], 'strategy_key': key})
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
                    self.history.append({"phase": "recovery_inspect", "document": document, "result": result})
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
                else:
                    raise ValueError("Unknown recovery strategy")
                context["recovery"] = {"failure": problem, "strategy": strategy, "approach": decision.get("approach", decision.get("reason", ""))}
                context["history"] = copy.deepcopy(self.history)
                self.history.append({"phase": "recovery", "failure": problem, "decision": decision})
                self._persist()
                return strategy == "inspect"
            except (PlanningFailure, ValueError) as exc:
                self._event({"kind": "recovery_rejected", "error": str(exc)})
                problem = failure("recovery_validation", exc, previous_category=problem["category"])
        raise RecoveryStopped("Automatic recovery budget exhausted; " + problem["error"])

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
