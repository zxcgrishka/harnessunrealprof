"""Human-readable task and permission reports."""
import json
from typing import Any

def _proposal_text(proposal):
    lines = ["Пакет " + proposal["batch_id"][:12]]
    if proposal.get("auto_save"):
        lines.append("Автосохранение включено для изменённых пакетов.")
    for command in proposal["commands"]:
        prefix = "Изменение" if command["id"] in proposal["write_ids"] else "Чтение"
        lines.append(prefix + " · " + json.dumps(command, ensure_ascii=False))
    lines.extend("Проверка · " + c["description"] for c in proposal["criteria"])
    return "\n".join(lines)


def _human_summary(result: dict[str, Any]) -> str:
    runtime = result.get("result", result)
    lines = []
    if result.get("question"):
        lines.append(result["question"])
        lines.append("Ответить: /answer " + result["task_id"] + " ВАШ ОТВЕТ")
    elif result.get("phase") == "paused":
        lines.append("Задача приостановлена. Продолжить: /resume " + result["task_id"])
    elif result.get("proposal"):
        lines.append("Ожидает подтверждения." if result["phase"] == "approval_required" else "Пакет отклонён.")
        lines.append(_proposal_text(result["proposal"]))
        lines.append("Для повторного осмотра и согласования используйте /resume " + result["task_id"])
    elif result.get("success"):
        lines.append("Preview ready; no mutation executed." if result.get("phase") == "preview" else "Success: Unreal state read." if result.get("read_only") else
                     "Success: execution and read-back completed." if result.get("phase") == "verify" else "Success: execution completed.")
        if result.get("phase") == "preview":
            lines.append(json.dumps(result.get("document", result.get("plan")), ensure_ascii=False, indent=2))
    else:
        lines.append("Failed during {}.".format(result.get("phase", "execution")))
        error = result.get("error")
        if not error:
            failed = next((c for c in runtime.get("commands", []) if not c.get("success", True)), None)
            if failed:
                error = "{} ({}): {}".format(failed.get("id"), failed.get("action"), failed.get("error"))
            elif runtime.get("errors"):
                error = runtime["errors"][0].get("message")
        if error:
            lines.append(str(error))
        for check in result.get("latest_acceptance", []):
            if not check.get("success") and check.get("error"):
                lines.append(check["error"])
                failed_step = check.get("failed_step")
                if failed_step:
                    expected = failed_step.get("expected", failed_step.get("minimum"))
                    threshold = {"gte": "at least ", "lte": "at most "}.get(failed_step.get("operator"), "")
                    lines.append("Observed {}. Expected {}{}.".format(
                        json.dumps(failed_step.get("actual"), ensure_ascii=False),
                        threshold,
                        json.dumps(expected, ensure_ascii=False)))
        if result.get("execution_succeeded"):
            lines.append("Changes executed, but verification is incomplete or failed.")
    for command in runtime.get("commands", []):
        if not command.get("success") or command.get("skipped"):
            continue
        data = command.get("data", {})
        if result.get("read_only"):
            lines.append(str(command.get("action", "Read result")) + ":\n" + json.dumps(data, ensure_ascii=False, indent=2))
            continue
        path = data.get("asset_path", data.get("path"))
        if path:
            lines.append("{}: {}".format(command["action"], path))
        if "total" in data:
            lines.append("{}: {} found{}".format(command["action"], data["total"], " (output truncated)" if data.get("truncated") else ""))
        actors = data.get("actors", [])
        shown = actors if result.get("success") else actors[:10]
        for actor in shown:
            lines.append("{}: location {}".format(actor.get("label", actor.get("name")), actor.get("location")))
        if len(shown) < len(actors):
            lines.append("… {} more actors; full observations are in the task audit.".format(len(actors) - len(shown)))
    if result.get("task_id"):
        lines.append("Task ID: " + result["task_id"])
    changed = result.get("changed_objects", runtime.get("changed_objects", []))
    if changed:
        lines.append("Changed objects: " + ", ".join(changed))
        if not result.get("success"):
            lines.append("Review these objects before retrying.")
    if result.get("audit_path", runtime.get("audit_path")):
        lines.append("Audit: " + result.get("audit_path", runtime.get("audit_path")))
    if result.get("diagnostics_path"):
        lines.append("Диагностика: " + result["diagnostics_path"])
    for item in result.get("acceptance", []):
        lines.append("{}: {}".format("PASS" if item["success"] else "FAIL", item["description"]))
    return "\n".join(lines)
