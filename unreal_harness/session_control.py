"""Cooperative task control, independent of the Unreal request mailbox."""
from .task_store import load_task, project_root


class OperatorPause(Exception):
    pass


def pause_path(project, task_id):
    root = project_root(project)
    path = root / "Saved/HarnessTasks" / (task_id + ".pause")
    if not path.resolve().is_relative_to(root):
        raise ValueError("Pause request is outside the project")
    return path


def request_pause(project, task_id):
    state = load_task(project, task_id)
    if state.get("status") != "running":
        raise ValueError("Task is not running")
    # A new attempt has a new ID. A late request cannot pause a resumed task.
    path = pause_path(project, task_id)
    try:
        path.touch(exist_ok=False)
    except FileExistsError:
        pass
    return {"task_id": task_id, "status": "pause_requested"}
