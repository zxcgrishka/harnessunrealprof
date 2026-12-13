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
from .guidance import enrich_catalog, tool_help, execution_feedback, resolve_known_help
from .providers import PlanningFailure
from .protocol import observed_actor_classes
from .recovery import RecoveryStopped, failure, revise_probe, effective_criteria, restore_probes, TERMINAL_FAILURES
from .policy import authorize, read_catalog, infer_read_only, explicitly_read_only, missing_explicit_capability, requests_play_verification
from .observability import project_observation, redact, summarize_previous_task
from .control import derive_state, command_key, signature, semantic_result, strategy_key
from .build_info import HOST_BUILD
from .permissions import ApprovalStop, MODES, review_batch
from .requirements import persistence_probes, persistence_errors
from .visual_evidence import requires_visual_review, visual_evidence
from .session_control import OperatorPause, pause_path
from .project_instructions import read_instructions


def compact(value, depth=0, targets=()):
    return project_observation(value, limit=60, targets=targets)


class TaskAgent:
    def __init__(self, transport, planner, *, max_steps=8, max_commands=80, task_timeout=300, hooks=None,
                 progress_callback=None, permissions="auto", approve=None, project_instructions=True):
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
        self.progress_callback = progress_callback
        self.hooks = hooks if hooks is not None else Hooks()
        self.transport, self.planner = transport, planner
        self.max_steps, self.max_commands, self.task_timeout = max_steps, max_commands, task_timeout

    def resume(self, task_id, *, answer=None):
        root = getattr(self.transport, "project_root", None)
        if root is None:
            raise ValueError("Resume requires a project-bound transport")
        state = load_task(root, task_id)
        if state.get("status") == "completed" or state["report"].get("success"):
            raise ValueError("Task already completed; use ask --session for a new request")
        task = state["task"]
        if state["report"].get("phase") == "clarification":
            if not isinstance(answer, str) or not answer.strip() or len(answer) > 2000:
                raise ValueError("Answer required (1–2000 characters): " + state["report"]["question"])
            task += "\nUser clarification: " + answer.strip()
        elif answer is not None:
            raise ValueError("This task is not awaiting clarification")
        return self.run(task, read_only=state["read_only"], verify=state.get("verify"), _resume=state)

    def run(self, task, *, read_only=False, verify=None, session=None, _resume=None):
        self.mode = self.permissions
        self.instructions_enabled = self.use_project_instructions and (_resume or {}).get("instructions_enabled", True)
        if _resume and _resume.get("permissions") in {"review", "plan"} and self.mode == "auto":
            self.mode = "review"
        read_only = read_only or self.mode == "read-only"
        inferred_read_only = infer_read_only(task)
        self.play_only = (bool(_resume.get("play_only")) and self.mode != "read-only" if _resume is not None else
                          not read_only and inferred_read_only and requests_play_verification(task)
                          and not explicitly_read_only(task))
        read_only = read_only or inferred_read_only
        self.hooks = self.configured_hooks if self.configured_hooks is not None else Hooks()
        self.started = time.monotonic()
        self.deadline = self.started + self.task_timeout
        self.command_count = 0
        self.available_actions = None
        self.runtime_schemas = None
        self.step_count = 0
        self.changed = set()
        self.history, self.events = [], []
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
        attached = False
        self.task = task
        self.read_only, self.verify = read_only, copy.deepcopy(verify)
        self.parent_task_id = (_resume or {}).get("task_id") or session
        self.previous_task = None
        self.pending_proposal = None
        self.resuming = _resume is not None
        self.status = "running"
        self.persistence_ready = False
        self.report = {"success": False, "phase": "starting"}
        self.metrics_before = copy.deepcopy(getattr(self.planner, 'metrics', {}))
        self.memory = None
        self.recovery_count = 0
        self.max_recoveries = getattr(self.planner, 'profile', {}).get('max_recoveries', 3)
        self.probe_overrides = {}
        self.last_observation_digest = None
        self.repeated_observations = 0
        self.observation_visits = {}
        try:
            with getattr(self.transport, "session", nullcontext)():
                if _resume is not None or session is not None:
                    if root is None:
                        raise ValueError("Sessions require a project-bound transport")
                    saved = recover_task(root, _resume or load_task(root, session))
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
                        self.criteria = copy.deepcopy(saved["criteria"])
                        if saved.get("report", {}).get("phase") == "approval_required":
                            self.pending_proposal = copy.deepcopy(saved["report"]["proposal"]["commands"])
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
                self.persistence_ready = True
                self.planner.task_deadline, self.planner.trace_callback = self.deadline, self._event
                attached = True
                self._event({'kind': 'host_build', **HOST_BUILD})
                instructions = read_instructions(root, (getattr(self.planner, "api_key", None),)) if root and self.instructions_enabled else None
                self.planner.project_instructions = instructions
                if instructions:
                    self._event({"kind": "project_instructions", "source": instructions["source"],
                                 "sha256": instructions["sha256"]})
                self.report = self._run(task, read_only=read_only, verify=verify)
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
        self.status = "completed" if self.report.get("success") else "stopped"
        if self.parent_task_id:
            self.report["parent_task_id"] = self.parent_task_id
        self.report.update(task_id=self.run_id, permissions=self.mode, steps=self.step_count, commands_submitted=self.command_count,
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
                if errors:
                    self.report["hook_errors"] = errors
                    if self.report.get("success"):
                        self.report.update(success=False, phase="hooks", error=errors[0], verification_succeeded=True)
            except (OSError, RuntimeError, ValueError) as exc:
                self.report.update(success=False, phase="hooks", error=str(exc))
        self.status = "completed" if self.report.get("success") else "stopped"
        last_check_index = next((i for i in range(len(self.history) - 1, -1, -1) if self.history[i].get('phase') == 'acceptance'), None)
        latest_checks = self.history[last_check_index].get('checks', []) if last_check_index is not None else []
        self.report['latest_acceptance'] = latest_checks
        stale = last_check_index is not None and any(any(is_mutating(c) for c in h.get('document', {}).get('commands', [])) for h in self.history[last_check_index + 1:])
        known_checks = [] if stale or 'unknown' in str(self.report.get('error', '')).lower() else latest_checks
        self.report['outcome'] = ('confirmed_success' if self.report.get('success') else 'refused' if self.report.get('error_category') == 'refusal'
                                  else 'unconfirmed' if self.report.get('phase') == 'unsupported' and not self.report.get('unsupported_verified')
                                  else 'unsupported' if self.report.get('phase') == 'unsupported'
                                  else 'partial_success' if any(c.get('success') for c in known_checks)
                                  else 'unconfirmed' if self.changed or self.report.get('phase') in {'budget', 'verify'} else 'error')
        self.report['remaining_checks'] = [c['id'] for c in self.criteria if not any(a.get('id') == c['id'] and a.get('success') for a in known_checks)]
        self.report["remaining_checks"].extend(c["id"] for c in latest_checks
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
            self._persist()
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
        return self.report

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
        event = redact(event, (getattr(self.planner, 'api_key', None),))
        self.events.append({"elapsed_seconds": round(time.monotonic() - self.started, 3), "recorded_at": now(), **copy.deepcopy(event)})
        self._persist()
        if self.progress_callback:
            self.progress_callback({**copy.deepcopy(self.events[-1]), "task_id": self.run_id, "seq": len(self.events) - 1})

    def _persist(self):
        if self.audit_path and self.persistence_ready:
            self.audit_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.audit_path.with_suffix(".tmp")
            state = {"schema_version": 1, "project": str(project_root(self.transport.project_root)),
                                            "status": self.status, "parent_task_id": self.parent_task_id, "permissions": self.mode,
                                            "instructions_enabled": self.instructions_enabled,
                                            "read_only": self.read_only, "play_only": self.play_only, "verify": self.verify,
                                            "hooks": self.hooks.settings(),
                                            "previous_task": self.previous_task,
                                            "task_id": self.run_id, "task": self.task, "criteria": self.criteria,
                                            'criteria_source': self.criteria_source,
                                            "probe_overrides": self.probe_overrides,
                                            "history": self.history, "events": self.events, "report": self.report,
                                            "control": derive_state(self.task, self.events, self.criteria)}
            state = redact(state, (getattr(self.planner, 'api_key', None),))
            temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            temporary.replace(self.audit_path)
            if self.memory:
                self.memory.save(state)

    def _hooks(self, event, *, best_effort=False, **payload):
        return self.hooks.emit(event, {"task_id": self.run_id, "task": self.task,
                              "project": str(getattr(self.transport, "project_root", "")),
                              "read_only": self.read_only, "criteria": self.criteria,
                              "changed_objects": sorted(self.changed), **payload},
                              record=self._event, remaining=self._remaining, best_effort=best_effort)

    def _submit(self, document, phase):
        self._check_pause()
        document = copy.deepcopy(document)
        document["run_id"] = uuid.uuid4().hex
        try:
            settings = getattr(self.planner, 'profile', {})
            document = authorize(document, self.available_actions,
                                 read_only=self.read_only or phase in {'research', 'research_preflight', 'reconcile', 'reconcile_preflight', 'acceptance', 'explicit_verification', 'recovery_inspect'},
                                 allow_play_verification=(not self.read_only or self.play_only)
                                 and phase in {'acceptance', 'explicit_verification'},
                                 max_mutations=settings.get('max_mutations'), max_reads=settings.get('max_reads'))
            validate_runtime_commands(document['commands'], self.runtime_schemas)
        except ValueError as exc:
            self._event({'kind': 'policy_rejected', 'phase': phase, 'category': 'permissions', 'error': str(exc)})
            raise
        count = len(expand_document_recipes(document)[0]["commands"])
        if self.command_count + count > self.max_commands:
            raise RuntimeError("Task command budget exhausted")
        review_batch(document, self.criteria, self.mode, self.approve, self._event)
        self._hooks("before_action", document=document, phase=phase)
        self._check_pause()
        remaining = self._remaining()
        self.command_count += count
        self._event({"kind": "unreal_request", "phase": phase, "document": document,
                     'policy': {'allowed': True, 'read_only': self.read_only, 'mutations': sum(is_mutating(c) for c in document['commands'])}})
        try:
            result = self.transport.submit(document, timeout=min(getattr(self.transport, "timeout", remaining), remaining))
        except (UnrealExecutionError, OSError) as exc:
            raise RuntimeError("Execution status is unknown; task stopped without retry: " + str(exc)) from exc
        validate_response(result, document, correlation=False)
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

    def _run(self, task, *, read_only, verify):
        capabilities = self._submit({"commands": [{"id": "capabilities", "action": "system.capabilities", "arguments": {}}]}, "capabilities")
        commands = capabilities.get("commands", [])
        if not capabilities.get("success") or not commands or not isinstance(commands[0].get("data"), dict):
            return {"success": False, "phase": "capabilities", "result": capabilities}
        data = commands[0]["data"]
        actions = data.get("actions")
        if not isinstance(actions, list) or not actions or any(not isinstance(name, str) for name in actions):
            raise ValueError("Capabilities must advertise a non-empty action list")
        catalog, self.runtime_schemas = runtime_catalog(data, actions, lambda: self._submit(
            {"commands": [{"id": "describe", "action": "system.describe_actions", "arguments": {}}]}, "capabilities"))
        catalog = enrich_catalog(catalog, task)
        catalog = [meta for meta in catalog if meta['name'] != 'level.delete_actor']
        if data.get("graph_bridge_available") is False:
            catalog = [meta for meta in catalog if not meta["name"].startswith(("graph.", "blueprint.graph."))]
        if read_only:
            play_tools = [meta for meta in catalog if self.play_only and meta["name"] == "gameplay.verify_startup"]
            catalog = read_catalog(catalog) + play_tools
        available = {meta["name"] for meta in catalog}
        self.available_actions = available
        play_requested = requests_play_verification(task)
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
        restored_help = derive_state(task, self.events, self.criteria)['help_cache']
        # Revalidate cached contracts against the current runtime and policy.
        restored_help = {query: tool_help(catalog, query, 'reconcile' if self.resuming else 'research')
                         for query, value in restored_help.items() if not value.get('name') or value.get('name') in available}
        context = {"capabilities": data, "action_catalog": catalog, "read_only": read_only, "play_only": self.play_only,
                   "known_help": restored_help,
                   "previous_task": self.previous_task}
        if hasattr(self.planner, 'prepare_fast_path'):
            self.planner._fast_recipe = None
            if not self.resuming and not self.previous_task:
                self.planner.prepare_fast_path(task, context)
        if self.memory:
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
            if self.step_count >= self.max_steps:
                return {"success": False, "phase": "budget", "error": "Step budget exhausted during tool discovery"}
            self.step_count += 1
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
        if (not self.criteria and not self.resuming and not read_only
                and self.step_count + 2 <= self.max_steps and hasattr(self.planner, 'prepare_bounded_plan')):
            review_context = {**context, 'history': copy.deepcopy(self.history)}
            bounded_plan = self.planner.prepare_bounded_plan(task, review_context)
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
                    revised = self.planner.prepare_bounded_plan(task, review_context)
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
            inspected = {command_key(c) for entry in self.history for c in entry.get("document", {}).get("commands", [])}
            inspection_rounds = sum(entry.get("phase") == "criteria_inspection" for entry in self.history)
            while True:
                preparation_context['observed_actor_classes'] = sorted(observed_actor_classes(
                    [event['result'] for event in self.events if event.get('kind') == 'unreal_response']))
                try:
                    preparation = self.planner.prepare_task(task, preparation_context)
                except PlanningFailure as exc:
                    self._recover(preparation_context, failure(getattr(exc, 'category', 'criteria_protocol'), exc))
                    continue
                validate_preparation(preparation)
                self._event({"kind": "task_preparation", "preparation": preparation})
                if preparation["status"] != "inspect":
                    break
                if inspection_rounds >= 2:
                    return {"success": False, "phase": "criteria_inspection", "error": "Criteria inspection budget exhausted"}
                document = self._normalize({"commands": preparation["inspection"]}, available, True)
                fresh = []
                for command in document["commands"]:
                    key = command_key(command)
                    if key not in inspected:
                        fresh.append(command)
                        inspected.add(key)
                if not fresh:
                    return {"success": False, "phase": "criteria_inspection", "error": "Planner repeated an inspection without requesting new evidence"}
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
        mutations = set()
        for event in self.events:
            document = event.get("document", {})
            if event.get("kind") == "unreal_request" and not document.get("dry_run"):
                mutations.update(self._signatures(document.get("commands", [])))
        for index in range(self.step_count, self.max_steps):
            self.step_count = index + 1
            self._remaining()
            context["phase"] = phase
            if self.memory:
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
                            "history": copy.deepcopy(self.history), "steps_remaining": self.max_steps - index,
                            "commands_remaining": self.max_commands - self.command_count, "seconds_remaining": round(self._remaining(), 2)}
            if self.play_only:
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
            if not isinstance(step, dict) or step.get("status") not in {"act", "finish", "unsupported", "recall", "help", "clarify"} or not isinstance(step.get("commands"), list):
                raise ValueError("Invalid next-step response")
            self._event({"kind": "agent_step", "index": index, "step": step})
            if step["status"] != "act" and step["commands"]:
                raise ValueError("Only act steps may contain commands")
            if step["status"] == "clarify":
                return self._clarification(step)
            if step["status"] == "unsupported":
                return {"success": False, "phase": "unsupported", "error": step.get("reason", "Task is unsupported")}
            if step["status"] == "help":
                self._provide_help(step, context, catalog, phase)
                continue
            if step["status"] == "recall":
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
                self.history.append({"phase": "memory", "query": query, "result": recalled})
                self._event({"kind": "memory_recall", "query": query, "result": recalled})
                continue
            if step["status"] == "finish":
                if phase in {"research", "reconcile"}:
                    raise ValueError("Research/reconciliation must execute reads before finish")
                probes = effective_criteria(self.criteria, self.probe_overrides)
                disk_checks = persistence_probes(task, self.history)
                reserved = {c["id"] for c in probes}
                for probe in disk_checks:
                    while probe["id"] in reserved:
                        probe["id"] += "_"
                    reserved.add(probe["id"])
                probes = [*probes, *disk_checks]
                cached_probes = {}
                responses = []
                for criterion in probes:
                    cmd = criterion["command"]
                    key = (cmd["action"], signature(cmd.get("arguments", {})))
                    if key not in cached_probes:
                        cached_probes[key] = self._submit({"commands": [cmd]}, "acceptance")
                    reply = copy.deepcopy(cached_probes[key])
                    if reply.get("commands"):
                        reply["commands"][0]["id"] = cmd["id"]
                    responses.append(reply)
                checks = evaluate_criteria(probes, responses)
                for check_result in checks[len(self.criteria):]:
                    check_result["host_requirement"] = "persistence"
                for error in persistence_errors(task, self.history):
                    checks.append(self._requirement_failure("save", error, reserved))
                visual = visual_evidence(task, self.events)
                if visual["required"]:
                    if visual["status"] != "passed":
                        checks.append(self._requirement_failure("visual", visual["reason"], reserved))
                    else:
                        checks.append({"id": self._requirement_id("visual", reserved), "host_requirement": "visual",
                                       "description": visual["reason"], "success": True})
                entry = {"phase": "acceptance", "checks": checks, "results": responses,
                         'probes': [copy.deepcopy(c['command']) for c in probes]}
                self.history.append(entry)
                self._event({'kind': 'verification', 'checks': checks})
                self._persist()
                if visual["required"] and visual["status"] != "passed":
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
                            continue
                    result = {"success": True, "phase": "verify", "acceptance": checks, "read_only": read_only,
                              "execution_succeeded": True, "verification": {"success": True, "results": responses}}
                    if extra is not None:
                        result["verification"]["explicit"] = extra
                    if read_only:
                        result["result"] = {"success": True, "commands": [c for response in responses for c in response.get("commands", [])]}
                    return result
                if bounded_plan or self.play_only:
                    reason = 'Play verification did not pass' if self.play_only else 'Plan read-back did not match'
                    return {'success': False, 'phase': 'verify', 'error': reason, 'acceptance': checks}
                phase = "action"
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
                signatures = self._signatures(document["commands"])
                if any(signature in mutations for signature in signatures):
                    raise ValueError("Repeated identical mutation blocked; inspect state and revise the step")
            except ValueError as exc:
                if bounded_plan:
                    return {'success': False, 'phase': 'preflight', 'error': str(exc)}
                if not hasattr(self.planner, "recover_step"):
                    raise
                self._recover(context, failure("plan_validation", exc))
                phase = "reconcile"
                continue
            # Reserve enough commands for the real submission before starting preflight.
            verification_reserve = (len(self.criteria) + len((verify or {}).get('commands', []))) if bounded_plan else 0
            if self.command_count + len(document["commands"]) * 2 + verification_reserve > self.max_commands:
                raise RuntimeError("Task command budget exhausted")
            preflight = self._submit(dict(document, dry_run=True), "preflight")
            if not preflight.get("success"):
                self.history.append({"phase": "preflight", "document": document, "result": preflight})
                self._persist()
                if bounded_plan:
                    err = '; '.join(c.get('error', '') for c in preflight.get('commands', []) if c.get('error')) or 'Bounded plan preflight failed'
                    return {'success': False, 'phase': 'preflight', 'error': err, 'result': preflight}
                phase = 'reconcile'
                context['phase'] = phase
                if index + 1 < self.max_steps and hasattr(self.planner, "recover_step"):
                    if self._recover(context, failure("preflight", "Plan was rejected before execution; no commands were executed")):
                        phase = 'action'
                continue
            mutations.update(signatures)
            result = self._submit(dict(document, dry_run=False), phase)
            if signatures:
                self.last_observation_digest = None
                self.repeated_observations = 0
                self.observation_visits.clear()
            self.last_execution = result
            self.history.append({"phase": phase, "document": document, "result": result})
            self._persist()
            if bounded_plan:
                if not result.get('success') or any(c.get('skipped') for c in result['commands']):
                    err = '; '.join(c.get('error', '') for c in result.get('commands', []) if c.get('error')) or 'Bounded plan execution failed'
                    return {'success': False, 'phase': 'action', 'error': err, 'result': result}
                bounded_executed = True
            if (result.get("success") and result.get("viewport_capture") and (bounded_plan or requires_visual_review(task))
                    and hasattr(self.planner, "review_viewport_capture")):
                self._review_capture(task, result, document["commands"])
            phase = "action" if result.get("success") else "reconcile"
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

    def _clarification(self, step):
        reason = step.get("reason")
        if step.get("commands") or not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ValueError("Clarification must contain one short question and no actions")
        question = " ".join(reason.split())
        self._event({"kind": "clarification_requested", "question": question})
        return {"success": False, "phase": "clarification", "question": question}

    def _review_capture(self, task, result, commands):
        capture = result["viewport_capture"]
        root = getattr(self.transport, "project_root", None)
        if root and isinstance(capture, dict) and capture.get("image_path"):
            expected = project_root(root) / "Saved/HarnessAudit" / ("viewport_" + result["run_id"] + ".png")
            if Path(capture["image_path"]).resolve() != expected:
                return
        review = self.planner.review_viewport_capture(task, capture, commands)
        if review is not None:
            self._event({"kind": "viewport_vlm_review", "viewport_capture": capture, "review": review})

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
                context['control_state'] = {k: state[k] for k in ('basis', 'phase', 'remaining_checks', 'confirmed_changes', 'last_error', 'mutation_epoch', 'budgets_used', 'backend_revision', 'backends')}
                cached = {**state['help_cache'], **context.get('known_help', {})}
                names = {m['name'] for m in context['action_catalog']}
                context['known_help'] = {query: tool_help(context['action_catalog'], query, context.get('phase', 'action'))
                                         for query, value in cached.items() if not value.get('name') or value.get('name') in names}
                step = self.planner.next_step(task, context)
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
        if step.get("commands") != []:
            raise ValueError("Help steps require an empty commands array")
        result = tool_help(catalog, step.get("help_query"), phase)
        query = result.get('name') or ' '.join(step['help_query'].strip().casefold().split())
        known = context.setdefault('known_help', {})
        if known.get(query) == result:
            raise RecoveryStopped('Repeated known tool contract; no additional model/recovery request submitted')
        known[query] = result
        context["tool_help"] = result
        self.history.append({"phase": "tool_help", "query": step["help_query"], "result": result})
        self._event({"kind": "tool_help", "query": query, "phase": phase, "result": result})
