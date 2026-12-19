"""Bounded inspect-plan-execute-verify orchestration."""
from __future__ import annotations

from typing import Any, Callable, Dict, Optional
from contextlib import nullcontext
import copy
import uuid
from .control import derive_state
from .hooks import Hooks, HookError
from .observability import redact
from .permissions import review_batch, ApprovalStop
from .requirements import guard_writes, persistence_errors, persistence_probes
from .dimensions import validate_dimension_plan, dimension_probes, verify_dimensions
from .acceptance import evaluate_criteria
from .execution import FileExecutionTransport, UnrealExecutionError
from .action_contract import validate_document, is_mutating, expand_document_recipes
from .verification import build_verification, evaluate_verification
from .compatibility import runtime_catalog, validate_runtime_commands
from .policy import authorize, read_catalog, infer_read_only

Planner = Callable[[str, Dict[str, Any]], Dict[str, Any]]



class AgentRun:
    """Drive one bounded Unreal task through a transport-neutral execution API."""
    HIGH_RISK_ACTIONS = {"object.call", "object.set", "backend.operation", "recipe.execute", "asset.duplicate", "project.save", "asset.save"}

    def __init__(self, transport: FileExecutionTransport, planner: Planner, *, permissions="auto", approve=None, hooks=None,
                 system_policy=None, authority=None, scopes=(), project_instructions=True):
        self.system_policy, self.authority, self.scopes = system_policy, authority, scopes
        self.instructions_enabled = project_instructions
        self.mode, self.approve, self.hooks = permissions, approve, hooks or Hooks()
        self.transport = transport
        self.planner = planner

    def run(self, task: str, *, verify: Optional[Dict[str, Any]] = None, read_only: bool = False, preview=False, approve=None) -> Dict[str, Any]:
        self._baseline = None
        self._world_evidence = []
        if hasattr(self.planner, '_previous_call'):
            self.planner._previous_call = None
            self.planner._server_window = None
        self.task, self.run_id = task, uuid.uuid4().hex
        read_only = read_only or self.mode == "read-only" or infer_read_only(task)
        preview = preview or self.mode == "plan"
        self._events, self._available_actions, self._read_only = [], None, read_only
        self._runtime_schemas = None
        session = getattr(self.transport, "reasoning_session", getattr(self.transport, "session", nullcontext))
        with session():
            previous = getattr(self.planner, "lifecycle", None)
            old_instructions = getattr(self.planner, "project_instructions", None)
            try:
                root = getattr(self.transport, "project_root", None)
                if root and hasattr(self.planner, "__dict__"):
                    from .project_instructions import read_instructions
                    self.planner.project_instructions = read_instructions(root, (getattr(self.planner, "api_key", None),),
                        system_policy=self.system_policy, scopes=self.scopes) if self.instructions_enabled else None
                if self.hooks.entries and hasattr(self.planner, "__dict__"):
                    self.planner.lifecycle = self._hook
                self._hook("session_start")
                self._hook("user_prompt_submit")
                result = self._run(task, verify=verify, read_only=read_only, preview=preview, approve=approve)
            except ApprovalStop as exc:
                result = {"success": False, "phase": exc.phase, "proposal": exc.proposal}
            except HookError as exc:
                result = {"success": False, "phase": "hooks", "error": str(exc)}
            finally:
                if root and hasattr(self.planner, "__dict__"):
                    self.planner.project_instructions = old_instructions
                if self.hooks.entries and hasattr(self.planner, "__dict__"):
                    self.planner.lifecycle = previous
            try:
                if result.get("success"):
                    self._hook("before_completion", {"report": result})
                if not result.get("success"):
                    self._hook("on_error", {"report": result, "scope": "task"})
                self._hook("on_task_complete", {"report": result})
                self._hook("session_end", {"report": result})
            except HookError as exc:
                result.update(success=False, phase="hooks", error=str(exc))
            if self.hooks.entries:
                result["hook_results"] = [e for e in self._events if e.get("kind") == "hook_result"]
            result['control'] = derive_state(task, self._events, phase=result.get('phase'))
            return result

    def _hook(self, event, data=None):
        if not self.hooks.entries:
            return {}
        secret = (getattr(self.planner, "api_key", None),)
        payload = {"task": self.task, "task_id": self.run_id, "read_only": self._read_only,
                   "project": str(getattr(self.transport, "project_root", "")), **(data or {})}
        return self.hooks.dispatch(event, redact(payload, secret),
                                   record=lambda item: self._events.append(redact(item, secret)))

    def _run(self, task: str, *, verify: Optional[Dict[str, Any]] = None, read_only: bool = False, preview=False, approve=None) -> Dict[str, Any]:
        capabilities = self._submit(self._batch("capabilities", "system.capabilities"))
        if not capabilities.get("success"):
            return {"success": False, "phase": "capabilities", "result": capabilities}
        commands = capabilities.get("commands")
        if not isinstance(commands, list) or not commands or not isinstance(commands[0], dict) or not isinstance(commands[0].get("data"), dict):
            return {"success": False, "phase": "capabilities", "error": "Invalid capabilities response", "result": capabilities}
        data = commands[0]["data"]
        self._world_evidence = [{"result": capabilities}]
        actions = data.get("actions")
        if actions is not None and (not isinstance(actions, list) or any(not isinstance(action, str) and not (isinstance(action, dict) and isinstance(action.get("name"), str)) for action in actions)):
            return {"success": False, "phase": "capabilities", "error": "Invalid action catalog", "result": capabilities}
        if actions == []:
            return {"success": False, "phase": "capabilities", "error": "Unreal advertised no actions", "result": capabilities}
        names = [action if isinstance(action, str) else action['name'] for action in actions] if actions is not None else None
        try:
            catalog, self._runtime_schemas = runtime_catalog(data, names, lambda: self._submit(
                self._batch('describe', 'system.describe_actions')))
        except ValueError as exc:
            return {"success": False, "phase": "capabilities", "error": str(exc), "result": capabilities}
        catalog = [meta for meta in catalog if meta['name'] != 'level.delete_actor']
        if data.get("graph_bridge_available") is False:
            catalog = [meta for meta in catalog if not meta["name"].startswith(("blueprint.graph.", "graph."))]
        if read_only:
            catalog = read_catalog(catalog)
        self._available_actions = {m['name'] for m in catalog}
        from .health import task_readiness
        if hasattr(self.transport, "reasoning_session"):
            required = {c["action"] for c in (verify or {}).get("commands", [])}
            if not read_only:
                required.add("project.inspect_state")
            ready = task_readiness(self.transport.project_root, self.planner, data, required_actions=required,
                                   probe_generation=hasattr(self.planner, "probe_capabilities")
                                   and getattr(self.planner, "profile", {}).get("probe_schema", True))
            self._events.append({"kind": "readiness", "report": ready})
            if not ready["success"]:
                return {"success": False, "phase": "readiness", "readiness": ready, "error": "Task preflight failed"}
            if not read_only:
                from .project_instructions import baseline_document
                doc = baseline_document(task, self.authority)
                inventory = self._submit(doc)
                if not inventory.get("success") or not inventory.get("commands"):
                    return {"success": False, "phase": "baseline", "error": "Could not inspect dirty packages"}
                self._baseline = inventory["commands"][0].get("data") or {}
        context = {"capabilities": data, "action_catalog": catalog, "read_only": read_only,
                   'control_state': derive_state(task, self._events, phase='planning')}
        try:
            from .skills import activate_skills
            activate_skills(self.planner, getattr(self.transport, "project_root", None), task,
                            self._available_actions, self._events.append, enabled=self.instructions_enabled)
            self._hook("before_plan")
            plan = self.planner(task, context)
            self._hook("after_plan", {"plan": plan})
        except (ValueError, RuntimeError) as exc:
            return {"success": False, "phase": "planning", "error": str(exc)}
        if isinstance(plan, dict) and "clarification" in plan:
            clarification = plan["clarification"]
            if not isinstance(clarification, dict) or not isinstance(clarification.get("question"), str) or not clarification["question"].strip():
                return {"success": False, "phase": "clarification", "error": "Malformed clarification"}
            return {"success": False, "phase": "clarification", "clarification": dict(clarification, task=task)}
        try:
            plan = validate_document(plan, planner=True)
            plan = authorize(plan, {m['name'] for m in catalog}, read_only=read_only)
            observations = []
            for command in plan['commands']:
                if command['action'] in {'level.set_actor_transform', 'level.set_actor_property'}:
                    selector = {k: v for k, v in command['arguments'].items() if k in {'actor_name', 'actor_label'}}
                    if 'actor_name' in selector:
                        selector = {'query': selector['actor_name']}
                    read = self._submit({'commands': [{'id': 'identity', 'action': 'level.inspect', 'arguments': selector}]})
                    observations.append({'result': read})
            guard_writes(task, plan['commands'], observations)
            if self.authority is not None:
                from .project_instructions import validate_authority
                validate_authority(plan, self.authority)
            mismatches = validate_dimension_plan(task, plan['commands'])
            if mismatches:
                raise ValueError('; '.join(mismatches))
            validate_runtime_commands(plan['commands'], self._runtime_schemas)
            if read_only and (any(is_mutating(c) for c in plan["commands"]) or plan.get("recipes")):
                raise ValueError("Read-only mode forbids mutations, recipes and save commands")
            if verify is not None:
                validate_document(verify)
                verify = expand_document_recipes(verify)[0]
                verify.pop("recipes", None)
                if not verify["commands"]:
                    raise ValueError("Explicit verification must not be empty")
                if any(is_mutating(c) for c in verify["commands"]):
                    raise ValueError("Verification must contain read-only actions only")
                validate_runtime_commands(verify['commands'], self._runtime_schemas)
            available = data.get("actions")
            if isinstance(available, list) and available:
                names = {a if isinstance(a, str) else a.get("name") for a in available}
                if any(c["action"] not in names for c in plan["commands"] + (verify["commands"] if verify else [])):
                    raise ValueError("Plan uses actions unavailable in the running Unreal harness")
            if data.get("graph_bridge_available") is False and any(c["action"].startswith(("blueprint.graph.", "graph.")) for c in plan["commands"]):
                raise ValueError("Graph bridge is unavailable in the running Unreal Editor")
        except (ValueError, TypeError) as exc:
            return {"success": False, "phase": "validation", "error": str(exc), "plan": plan}
        if not isinstance(plan, dict) or not isinstance(plan.get("commands"), list):
            return {"success": False, "phase": "validation", "error": "planner must return a command document"}
        dry_run = dict(plan); dry_run["dry_run"] = True
        planned = self._submit(dry_run)
        if not planned.get("success"):
            return self._failure("plan", planned, plan=planned)
        if preview:
            return {"success": True, "phase": "preview", "preview": True, "plan": planned, "document": plan}
        high_risk = [command for command in plan["commands"] if is_mutating(command) and self._is_high_risk(command)]
        if any(is_mutating(c) for c in plan["commands"]):
            self._hook("permission_request", {"document": plan, "mode": self.mode})
            review_batch(dict(plan, dry_run=False), [], self.mode, self.approve, self._events.append)
        if high_risk and self.mode == "auto" and (approve is None or not approve({"plan": planned, "high_risk_commands": high_risk})):
            return {"success": False, "phase": "approval_required" if approve is None else "approval_denied",
                    "plan": planned, "high_risk_commands": high_risk}
        # dry_run validates only; even a read-only task must actually execute.
        read_only = not any(is_mutating(c) for c in plan["commands"]) and not plan.get("recipes")
        executed = self._submit(dict(plan, dry_run=False))
        if not executed.get("success"):
            return self._failure("execute", executed, plan=planned, result=executed)
        if read_only and verify is None:
            return {"success": True, "phase": "execute", "plan": planned, "result": executed, "read_only": True}
        assertions = []
        automatic = build_verification(plan, executed)
        generated_verification = False
        if verify is None and automatic[2] and hasattr(self.planner, "plan_verification"):
            try:
                generated = self.planner.plan_verification(task, {"capabilities": data, "action_catalog": catalog,
                                                                 "plan": plan, "execution_result": executed})
                assertions = generated.get("assertions", [])
                verify = dict(generated)
                verify.pop("assertions", None)
                self._validate_assertions(assertions, verify)
                validate_document(verify)
                verify = expand_document_recipes(verify)[0]
                verify.pop("recipes", None)
                if any(is_mutating(command) for command in verify["commands"]):
                    raise ValueError("Verification must contain read-only actions")
                if actions is not None:
                    available_names = {a if isinstance(a, str) else a["name"] for a in actions}
                    if any(c["action"] not in available_names for c in verify["commands"]):
                        raise ValueError("Verification uses unavailable actions")
                generated_verification = True
            except (ValueError, TypeError, AttributeError, RuntimeError) as exc:
                return {"success": False, "phase": "verify_plan", "error": str(exc), "plan": planned,
                        "result": executed, "execution_succeeded": True}
        if verify is None:
            verify, checks, uncovered = automatic
        else:
            checks, uncovered = [], [] if generated_verification else list(automatic[2])
            used = {command["id"] for command in verify["commands"]}
            for command, check in zip(automatic[0]["commands"], automatic[1]):
                identifier = "host_" + command["id"]
                while identifier in used:
                    identifier = "host_" + identifier
                used.add(identifier)
                verify["commands"].append(dict(command, id=identifier))
                checks.append(dict(check, id=identifier))
            validate_document(verify)
        self._hook("before_verification", {"document": verify})
        verified = self._submit(dict(verify, dry_run=False)) if verify["commands"] else {"success": True, "commands": []}
        errors = evaluate_verification(verified, checks) + uncovered
        history = [{"phase": "action", "document": dict(plan, dry_run=False), "result": executed}]
        errors.extend(persistence_errors(task, history))
        disk = persistence_probes(task, history)
        from .goal_checks import goal_probes, verify_goal
        geometry = dimension_probes(task, history=history)
        for probes, evaluator in [(goal_probes(task), lambda replies: verify_goal(task, replies, history)), (disk, lambda replies: evaluate_criteria(disk, replies)),
                                  (geometry, lambda replies: verify_dimensions(task, replies, history=history))]:
            if probes:
                replies = [self._submit({"commands": [p["command"]]}) for p in probes]
                errors.extend(c["description"] for c in evaluator(replies) if not c.get("success"))
        assertion_results = self._evaluate_assertions(assertions, verified)
        errors += ["Postcondition assertion failed: " + item["assertion"]["path"] for item in assertion_results if not item["success"]]
        if any(command.get("skipped") for command in verified.get("commands", [])):
            errors.append("Read-back verification commands were skipped")
        result = {"success": bool(verified.get("success")) and not errors, "phase": "verify",
                  "plan": planned, "result": executed, "verification": verified,
                  "verification_errors": errors, "execution_succeeded": True}
        from .requirements import requests_save
        if result['success'] and requests_save(task) and any(is_mutating(c) for c in plan['commands']):
            from .reopen import verify_single_pass
            report = verify_single_pass(getattr(self.transport, 'project_root', None) or '', task,
                                        self._world_evidence + history + [{'verification_document': verify}], verified, checks, assertions)
            result['reopen'] = report
            if not report['success']:
                result['success'] = False
                errors.append(report.get('error', 'Could not verify the latest revision after reopening'))
        self._hook("after_verification", {"result": result})
        if assertions:
            result["assertions"] = assertion_results
        if not result["success"]:
            result.update(self._failure_details(verified))
            result["error"] = "; ".join(errors) or "Read-back verification failed"
        return result

    @staticmethod
    def _validate_assertions(assertions, document):
        if not isinstance(assertions, list) or not assertions or not document.get("commands"):
            raise ValueError("Verification needs commands and concrete assertions")
        ids = {command["id"] for command in document["commands"]}
        for assertion in assertions:
            if (not isinstance(assertion, dict) or assertion.get("command_id") not in ids or
                    assertion.get("operator") not in {"equals", "not_equals", "exists"} or
                    not isinstance(assertion.get("path"), str) or not assertion["path"].startswith("$.") or
                    (assertion["operator"] != "exists" and "value" not in assertion)):
                raise ValueError("Malformed verification assertion")

    @staticmethod
    def _evaluate_assertions(assertions: list[Dict[str, Any]], verified: Dict[str, Any]) -> list[Dict[str, Any]]:
        import re
        results = []
        command_results = {item.get("id"): item for item in verified.get("commands", []) if isinstance(item, dict)}
        for assertion in assertions:
            value: Any = command_results.get(assertion["command_id"], {}).get("data")
            path = assertion["path"][2:]
            tokens = re.findall(r"(?:^|\.)([A-Za-z_][A-Za-z0-9_]*)|\[([0-9]+)\]", path)
            if not tokens or "".join(("." if index and field else "") + (field or "[" + item + "]")
                                      for index, (field, item) in enumerate(tokens)) != path:
                results.append({"assertion": assertion, "success": False, "actual": None})
                continue
            exists = True
            for field, index in tokens:
                try:
                    value = value[field] if field else value[int(index)]
                except (KeyError, IndexError, TypeError):
                    exists = False
                    break
            operator = assertion["operator"]
            expected = assertion.get("value")
            passed = (exists if operator == "exists" else exists and (value == expected if operator == "equals" else value != expected))
            passed = passed and command_results.get(assertion["command_id"], {}).get("success") is True
            results.append({"assertion": assertion, "success": passed, "actual": value if exists else None})
        return results

    @classmethod
    def _is_high_risk(cls, command: Dict[str, Any]) -> bool:
        action = command.get("action", "")
        if action in cls.HIGH_RISK_ACTIONS:
            return True
        arguments = command.get("arguments", {})
        return isinstance(arguments, dict) and arguments.get("conflict_mode") == "update"


    def _submit(self, document):
        document = authorize(document, self._available_actions, read_only=self._read_only)
        try:
            validate_runtime_commands(document['commands'], self._runtime_schemas)
            if self._baseline is not None:
                from .project_instructions import validate_write_baseline
                validate_write_baseline(expand_document_recipes(document)[0], self._baseline, self.authority)
        except ValueError as exc:
            return {'success': False, 'error': str(exc),
                    'errors': [{'code': 'runtime_schema_mismatch', 'message': str(exc)}]}
        document = dict(document, run_id=document.get('run_id') or uuid.uuid4().hex)
        self._hook("before_action", {"document": document})
        self._events.append({'kind': 'unreal_request', 'document': copy.deepcopy(document)})
        try:
            result = self.transport.submit(document)
            call = getattr(self.planner, '_previous_call', None)
            if call and not document.get('dry_run'):
                call[1].update(execution='succeeded' if result.get('success') else 'failed',
                               run_id=document['run_id'], commands=[{'id': c.get('id'), 'success': c.get('success'),
                               'skipped': c.get('skipped', False)} for c in result.get('commands', [])])
            self._events.append({'kind': 'unreal_response', 'request_id': document['run_id'], 'result': copy.deepcopy(result)})
            self._hook("after_action", {"document": document, "result": result})
            return result
        except (UnrealExecutionError, OSError) as exc:
            return {"success": False, "error": str(exc), "errors": [{"code": "transport_error", "message": str(exc)}],
                    "execution_status": "unknown" if not document.get("dry_run") else "not_executed"}

    @staticmethod
    def _failure(phase: str, result: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
        response = {"success": False, "phase": phase, "result": result}
        response.update(extra); response.update(AgentRun._failure_details(result))
        return response

    @staticmethod
    def _failure_details(result: Dict[str, Any]) -> Dict[str, Any]:
        details: Dict[str, Any] = {}
        for key in ("failed_command", "failed_action", "partial_changes", "changed_objects", "audit_path"):
            if key in result:
                details[key] = result[key]
        commands = result.get("commands")
        if isinstance(commands, list):
            failed = next((item for item in commands if isinstance(item, dict) and not item.get("success", True)), None)
            if failed:
                details.setdefault("failed_command", failed.get("id"))
                details.setdefault("failed_action", failed.get("action"))
                changed = failed.get("changed_objects") or []
                if changed:
                    details.setdefault("partial_changes", True)
                    details.setdefault("changed_objects", changed)
        if "failed_command" not in details and isinstance(result.get("errors"), list) and result["errors"]:
            error = result["errors"][0]
            if isinstance(error, dict) and "command_id" in error:
                details["failed_command"] = error["command_id"]
        if "changed_objects" in result and result.get("changed_objects"):
            details.setdefault("partial_changes", True)
        return details

    @staticmethod
    def _batch(command_id: str, action: str) -> Dict[str, Any]:
        return {"format_version": "1.0", "dry_run": False,
                "commands": [{"id": command_id, "action": action, "arguments": {}}]}
