"""Explicitly configured local lifecycle hooks; argv execution without a shell."""
import copy
import fnmatch
import hashlib
import json
import math
import os
import subprocess
import tempfile
import time
from pathlib import Path

from .action_contract import is_mutating

EVENT_REGISTRY = {
    **{name: {"kind": "gate"} for name in (
        "before_action", "session_start", "user_prompt_submit", "before_llm_request",
        "before_plan", "permission_request", "before_completion", "before_verification", "on_recovery", "memory_write")},
    **{name: {"kind": "notification"} for name in (
        "after_action", "on_error", "on_task_complete", "session_end", "before_compaction",
        "after_compaction", "after_llm_response", "after_plan", "after_verification")},
    "context_build": {"kind": "context"},
}
EVENTS = set(EVENT_REGISTRY)


class HookError(RuntimeError):
    pass


def _receipt_dir():
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(base) / "UnrealHarness" / "hook-receipts"


def _receipt(project, task_id):
    root = Path(project).resolve()
    directory = _receipt_dir().resolve()
    if directory.is_relative_to(root):
        raise HookError("Hook receipts must be outside the Unreal project")
    key = hashlib.sha256(json.dumps([str(root), task_id]).encode()).hexdigest()
    return directory / key


def _digest(settings):
    return hashlib.sha256(json.dumps(settings, sort_keys=True, allow_nan=False).encode()).hexdigest()


def verify_saved_hooks(project, task_id, settings):
    """Project files alone cannot authorize launching local processes."""
    path = _receipt(project, task_id)
    if path.is_file():
        if path.read_text(encoding="ascii") == _digest(settings):
            return
    elif settings is None or (isinstance(settings, dict) and settings.get("entries") == []):
        return
    raise HookError("Saved hooks do not match a local approval. Pass --hooks with a trusted configuration.")


class Hooks:
    def __init__(self, entries=(), *, cwd=None):
        self.entries = copy.deepcopy(list(entries))
        self.cwd = Path(cwd).resolve() if cwd else (Path.cwd() if self.entries else None)
        names = set()
        for entry in self.entries:
            if not isinstance(entry, dict) or set(entry) - {"event", "name", "command", "timeout", "actions", "mutating_only", "priority", "failure_policy"}:
                raise ValueError("Invalid hook fields")
            if not isinstance(entry.get("event"), str) or entry["event"] not in EVENTS or not isinstance(entry.get("name"), str) or not entry["name"].strip() or entry["name"] in names:
                raise ValueError("Hooks require a supported event and unique nonempty name")
            names.add(entry["name"])
            if type(entry.get("priority", 0)) is not int or not -1000 <= entry.get("priority", 0) <= 1000:
                raise ValueError("Hook priority must be an integer between -1000 and 1000")
            if entry.get("failure_policy", "stop") not in {"stop", "continue"}:
                raise ValueError("Hook failure_policy must be stop or continue")
            argv = entry.get("command")
            if not isinstance(argv, list) or not argv or any(not isinstance(a, str) or not a or "\0" in a for a in argv):
                raise ValueError("Hook command must be a nonempty argv array")
            timeout = entry.setdefault("timeout", 10)
            if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 60:
                raise ValueError("Hook timeout must be between 0 and 60 seconds")
            patterns = entry.get("actions", [])
            if not isinstance(patterns, list) or any(not isinstance(p, str) or not p for p in patterns):
                raise ValueError("Hook actions must be an array of patterns")
            if type(entry.get("mutating_only", False)) is not bool:
                raise ValueError("Hook mutating_only must be boolean")
            if entry["event"] not in {"before_action", "after_action"} and (patterns or entry.get("mutating_only")):
                raise ValueError("Action filters are supported only for action hooks")
        if len(self.entries) > 32:
            raise ValueError("At most 32 hooks are allowed")

    @classmethod
    def from_file(cls, path, *, expected_digest=None):
        path = Path(path).expanduser().resolve()
        config = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict) or set(config) != {"version", "hooks"} or type(config["version"]) is not int or config["version"] != 1 or not isinstance(config["hooks"], list):
            raise ValueError("Hook config must contain version: 1 and hooks: []")
        hooks = cls(config["hooks"], cwd=path.parent)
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
        if event not in EVENT_REGISTRY:
            raise ValueError("Unknown hook event: " + str(event))
        errors, extensions = [], {}
        for hook in sorted(self.entries, key=lambda h: h.get("priority", 0)):
            if hook["event"] != event:
                continue
            commands = payload.get("document", {}).get("commands", [])
            eligible = [c for c in commands if not hook.get("mutating_only") or is_mutating(c)]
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
        # Spool output so a verbose helper does not exhaust host memory.
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            completed = subprocess.run(argv, input=(json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"),
                                       stdout=stdout, stderr=stderr, cwd=self.cwd, timeout=timeout, shell=False,
                                       env={**{k: v for k, v in os.environ.items() if k.upper() in {
                                           "PATH", "SYSTEMROOT", "WINDIR", "PATHEXT", "TEMP", "TMP", "TMPDIR",
                                           "LANG", "LC_ALL", "COMSPEC", "SYSTEMDRIVE"}},
                                           "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            stdout.seek(0)
            data = stdout.read(65537)
            stderr.seek(0)
            detail = stderr.read(4000).decode("utf-8", errors="replace")
            if completed.returncode:
                raise HookError("exit code {}: {}".format(completed.returncode, detail))
            if len(data) > 65536:
                raise HookError("stdout exceeds 64 KiB")
            return json.loads(data.decode("utf-8")) if data.strip() else None
