"""Local receipts bind saved hooks to explicit operator selection."""
import os
import json
import hashlib
from pathlib import Path
from .types import HookError

def _receipt_dir():
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(base) / "UnrealHarness" / "hook-receipts"


def _receipt(project, task_id):
    root = Path(project).resolve()
    from . import _receipt_dir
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
