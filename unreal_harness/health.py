"""Actionable project and connection diagnostics without asset mutations."""
import ast
import json
import os
from pathlib import Path

from .execution import FileExecutionTransport, UnrealExecutionError, validate_response
from .providers import ProviderError, list_models
from .compatibility import validate_runtime
from .action_contract import expand_document_recipes, is_mutating, validate_document


def inspect_pending(root):
    runtime = root / "Content/Python"
    pending_path = runtime / "harness.pending.json"
    if not pending_path.exists():
        return None
    check = {"name": "pending", "status": "fail", "pending_path": str(pending_path),
             "actions_path": str(runtime / "actions.json"), "result_path": str(runtime / "result.json"),
             "publication": "unconfirmed", "execution_status": "unknown", "audit_paths": []}
    try:
        pending = json.loads(pending_path.read_text(encoding="utf-8-sig"))
        validate_document(pending)
        run_id = pending.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise ValueError("invalid pending run_id")
    except (OSError, ValueError, TypeError) as exc:
        check.update(message="Invalid pending request: " + str(exc),
                     fix="Review harness.pending.json with Editor closed")
        return check
    check["run_id"] = run_id
    commands = expand_document_recipes(pending)[0]["commands"]
    check["may_mutate"] = not pending.get("dry_run", False) and any(is_mutating(command) for command in commands)
    try:
        actions = json.loads((runtime / "actions.json").read_text(encoding="utf-8-sig"))
        if actions == pending:
            check["publication"] = "published"
        elif isinstance(actions, dict) and actions.get("run_id") == run_id:
            check["publication_error"] = "Mailbox content differs from the pending document for the same run_id"
        else:
            check["publication_error"] = "Current mailbox does not contain the pending request"
    except (OSError, ValueError) as exc:
        check["publication_error"] = str(exc)

    candidates = [runtime / "result.json", *sorted((root / "Saved/HarnessAudit").glob("*.json"))]
    confirmed = None
    for path in candidates:
        try:
            envelope = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(envelope, dict):
                continue
            result = envelope.get("result", envelope)
            if not isinstance(result, dict) or result.get("run_id") != run_id:
                continue
            if "submitted_document" in envelope and envelope["submitted_document"] != pending:
                continue
            validate_response(result, pending)
        except (OSError, ValueError, TypeError, UnrealExecutionError):
            continue
        if path != runtime / "result.json":
            check["audit_paths"].append(str(path))
        if confirmed is None:
            confirmed = result
            check["evidence_path"] = str(path)
    if confirmed is None:
        check.update(message="Unacknowledged request " + run_id + ". Execution status is unknown",
                     fix="Review the pending document, result.json and Saved/HarnessAudit before retrying. Recover the saved task through resume")
    else:
        check.update(status="warning", message="Confirmed response for pending request " + run_id + ". Recover the saved task before continuing",
                     execution_status="confirmed_success" if confirmed["success"] else "confirmed_failure",
                     changed_objects=confirmed.get("changed_objects", []))
    return check


def inspect_project(project, *, allow_runtime_drift=False):
    requested = Path(project).expanduser().resolve()
    root = requested.parent if requested.suffix.lower() == ".uproject" else requested
    checks = []
    def record(name, status, message, fix=None):
        check = {"name": name, "status": status, "message": message}
        if fix:
            check["fix"] = fix
        checks.append(check)

    projects = [requested] if requested.suffix.lower() == ".uproject" else list(root.glob("*.uproject"))
    if len(projects) != 1 or not projects[0].is_file():
        record("project", "fail", "Expected one existing .uproject", "Pass --project with the exact .uproject path")
        return root, checks
    try:
        data = json.loads(projects[0].read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("project JSON must be an object")
        record("project", "pass", str(projects[0]))
    except (OSError, ValueError) as exc:
        record("project", "fail", str(exc), "Repair the .uproject JSON")
        return root, checks
    association = str(data.get("EngineAssociation", ""))
    if association[:1].isdigit() and association.split(".")[:2] != ["5", "8"]:
        record("engine", "fail", "Expected Unreal 5.8; found " + association, "Use an Unreal 5.8 project")
    else:
        record("engine", "pass" if association.startswith("5.8") else "warning", association if association.startswith("5.8") else "EngineAssociation does not declare a version; confirm through live capabilities")
    plugin_entries = data.get("Plugins", [])
    if not isinstance(plugin_entries, list):
        plugin_entries = []
    enabled = {entry.get("Name") for entry in plugin_entries if isinstance(entry, dict) and entry.get("Enabled") is True}
    missing = {"PythonScriptPlugin", "EditorScriptingUtilities", "UnrealCodexGraph"} - enabled
    record("plugins", "fail" if missing else "pass", "Missing: " + ", ".join(sorted(missing)) if missing else "Required plugins enabled",
           "Run scripts/install.py --project PATH --enable-plugins" if missing else None)
    distribution = Path(__file__).resolve().parents[1]
    for filename in ("action_contract.py", "execute_actions.py", "backend_registry.py", "init_unreal.py"):
        installed = root / "Content/Python" / filename
        source = Path(__file__).with_name(filename) if filename == "action_contract.py" else distribution / "templates/unreal-project/Content/Python" / filename
        fix = "Run scripts/install.py --project PATH --runtime-only, then restart Editor"
        try:
            content = installed.read_text(encoding="utf-8-sig")
            ast.parse(content)
            if source.is_file() and content != source.read_text(encoding="utf-8-sig"):
                record(filename, "warning" if allow_runtime_drift else "fail", "Installed runtime is outdated or modified", fix)
            else:
                record(filename, "pass", "Installed runtime syntax and available source comparison passed")
        except (OSError, SyntaxError, ValueError) as exc:
            record(filename, "fail", str(exc), fix)
    pending = inspect_pending(root)
    if pending is not None:
        checks.append(pending)
    return root, checks


def diagnose(project, *, offline=False, endpoint=None, model=None, api_key=None, timeout=5.0,
             transport_factory=FileExecutionTransport, models_loader=list_models):
    root, checks = inspect_project(project)
    local_ready = not any(check["status"] == "fail" or check["name"] == "pending" for check in checks)
    if not offline:
        if local_ready:
            try:
                transport = transport_factory(root, timeout=timeout)
                response = transport.submit({"commands": [{"id": "doctor", "action": "system.capabilities", "arguments": {}}]})
                commands = response.get("commands", [])
                if not response.get("success") or not commands or not isinstance(commands[0].get("data"), dict):
                    raise UnrealExecutionError("Invalid or failed capabilities response")
                capabilities = commands[0]["data"]
                validate_runtime(capabilities)
                checks.append({"name": "editor", "status": "pass", "message": "Watcher responded; engine " + str(capabilities.get("engine_version", "unknown"))})
                checks.append({"name": "graph_bridge", "status": "pass" if capabilities.get("graph_bridge_available") else "warning",
                               "message": "Graph bridge available" if capabilities.get("graph_bridge_available") else "Graph bridge unavailable; graph operations cannot run"})
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                fix = "Wait for the other CLI task to finish" if "Another harness task" in str(exc) else "Open this project in Editor and check [AI WATCHER] in Output Log"
                checks.append({"name": "editor", "status": "fail", "message": str(exc), "fix": fix})
                pending = inspect_pending(root)
                if pending is not None:
                    checks.append(pending)
        else:
            checks.append({"name": "editor", "status": "skipped", "message": "Resolve project/runtime/pending failures first"})
        try:
            models = models_loader(endpoint=endpoint, api_key=api_key, timeout=timeout)
            checks.append({"name": "llm_server", "status": "pass", "message": "Model discovery succeeded; generation is not tested", "models": models})
            selected = model or os.environ.get("UNREAL_HARNESS_LLM_MODEL")
            checks.append({"name": "model", "status": "pass" if selected in models else "fail",
                           "message": "Selected model: " + str(selected) if selected else "No model configured",
                           **({"fix": "Set --model to one of: " + ", ".join(models)} if selected not in models else {})})
        except (ProviderError, OSError, ValueError) as exc:
            fix = "Check the API key and server access permissions" if "HTTP 401" in str(exc) or "HTTP 403" in str(exc) else "Start the model server and check --endpoint (base URL, including /v1 when required)"
            checks.append({"name": "llm_server", "status": "fail", "message": str(exc), "fix": fix})
    return {"success": not any(check["status"] == "fail" for check in checks), "offline": offline, "project": str(root), "checks": checks}


def summarize(report):
    lines = ["Project: " + report["project"]]
    for check in report["checks"]:
        lines.append("{} {}: {}".format(check["status"].upper(), check["name"], check["message"]))
        if "fix" in check:
            lines.append("  Next: " + check["fix"])
        if "models" in check:
            lines.append("  Models: " + ", ".join(check["models"]))
        if check["name"] == "pending" and "publication" in check:
            lines.append("  Publication: " + check["publication"] + " (" + check["actions_path"] + ")")
            lines.append("  Execution: " + check["execution_status"])
            if "may_mutate" in check:
                lines.append("  Request may mutate assets: " + str(check["may_mutate"]))
            lines.append("  Pending document: " + check["pending_path"])
            lines.append("  Result mailbox: " + check["result_path"])
            if "publication_error" in check:
                lines.append("  Publication detail: " + check["publication_error"])
            if "evidence_path" in check:
                lines.append("  Confirmed evidence: " + check["evidence_path"])
            if check["audit_paths"]:
                lines.append("  Audit: " + ", ".join(check["audit_paths"]))
            if check.get("changed_objects"):
                lines.append("  Changed objects: " + ", ".join(check["changed_objects"]))
    lines.append("Diagnostics: " + ("PASS (offline)" if report["offline"] else "PASS") if report["success"] else "Diagnostics: FAIL")
    return "\n".join(lines)
