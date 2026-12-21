"""Synchronous hook dispatch, gate decisions and recorded observations."""
import copy
import fnmatch
import json
import subprocess
import time
from pathlib import Path
from ..security.permissions import requires_write_permission
from .types import EVENTS, EVENT_REGISTRY, HookError, canonical_event
from .config import validate_entries, read_config
from .approval import _digest, _receipt
from .commands import execute

class Hooks:
    def __init__(self, entries=(), *, cwd=None):
        self.entries = validate_entries(entries)
        self.cwd = Path(cwd).resolve() if cwd else (Path.cwd() if self.entries else None)

    @classmethod
    def from_file(cls, path, *, expected_digest=None):
        path, entries = read_config(path)
        hooks = cls(entries, cwd=path.parent)
        if expected_digest is not None and hooks.digest() != expected_digest:
            raise HookError("Hook configuration changed. Review it and select it again with /hooks.")
        return hooks

    def digest(self):
        return _digest(self.settings())

    def settings(self):
        return {"entries": self.entries, "cwd": str(self.cwd) if self.cwd else None}

    def remember(self, project, task_id):
        if self.entries:
            path = _receipt(project, task_id)
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with path.open("x", encoding="ascii") as receipt:
                receipt.write(_digest(self.settings()))

    def emit(self, event, payload, *, record, remaining=None, best_effort=False):
        return self.dispatch(event, payload, record=record, remaining=remaining,
                             best_effort=best_effort)["errors"]

    def dispatch(self, event, payload, *, record, remaining=None, best_effort=False):
        event = canonical_event(event)
        if event not in EVENT_REGISTRY:
            raise ValueError("Unknown hook event: " + str(event))
        errors, extensions = [], {}
        for hook in sorted(self.entries, key=lambda h: h.get("priority", 0)):
            if hook["event"] != event:
                continue
            commands = payload.get("document", {}).get("commands", [])
            eligible = [c for c in commands if not hook.get("mutating_only") or requires_write_permission(c)]
            patterns = hook.get("actions", [])
            if event in {"before_action", "after_action"} and (hook.get("mutating_only") or patterns):
                if not any(not patterns or any(fnmatch.fnmatchcase(c["action"], p) for p in patterns) for c in eligible):
                    continue
            started = time.monotonic()
            policy = hook.get("failure_policy", "stop")
            item = {"kind": "hook_result", "event": event, "name": hook["name"], "success": False,
                    "priority": hook.get("priority", 0), "failure_policy": policy}
            denied = False
            try:
                timeout = hook["timeout"]
                if remaining is not None:
                    timeout = min(timeout, remaining())
                output = self._execute(hook["command"], {**copy.deepcopy(payload), "event": event}, timeout)
                kind = EVENT_REGISTRY[event]["kind"]
                if kind in {"gate", "context"}:
                    if output is None and event != "before_action":
                        output = {}
                    allowed_keys = {"allow", "reason", "context"} if kind == "context" else {"allow", "reason"}
                    if (not isinstance(output, dict) or set(output) - allowed_keys
                            or ("allow" in output and type(output["allow"]) is not bool)
                            or ("reason" in output and not isinstance(output["reason"], str))
                            or (event == "before_action" and "allow" not in output)):
                        raise HookError(event + " must return allow/reason" + (" and optional context" if kind == "context" else ""))
                    if output.get("allow") is False:
                        denied = True
                        raise HookError("Blocked: " + output.get("reason", "hook denied the event"))
                    if "context" in output:
                        context = output["context"]
                        if not isinstance(context, dict) or len(json.dumps(context, ensure_ascii=False, allow_nan=False).encode("utf-8")) > 16384:
                            raise HookError("Hook context must be an object of at most 16 KiB")
                        extensions[hook["name"]] = copy.deepcopy(context)
                elif event not in {"after_action", "on_error", "on_task_complete"} and output not in (None, {}):
                    raise HookError("Notification hooks cannot change state or inject context")
                item.update(success=True, output=output)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                message = "Hook " + hook["name"] + " (" + event + "): " + str(exc)
                item["error"] = message
                errors.append(message)
            item["elapsed_seconds"] = round(time.monotonic() - started, 6)
            record(item)
            if not item["success"] and not best_effort and (denied or policy == "stop"):
                raise HookError(errors[-1])
        return {"errors": errors, "context_extensions": {"hook_context": extensions} if extensions else {}}

    def _execute(self, argv, payload, timeout):
        return execute(argv, payload, timeout, cwd=self.cwd)


HookManager = Hooks
