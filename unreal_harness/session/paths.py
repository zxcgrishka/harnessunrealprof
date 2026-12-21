"""Resolve one canonical project boundary for storage and instructions."""
from pathlib import Path


def project_root(project):
    root = Path(project).expanduser().resolve()
    return root.parent if root.suffix.lower() == ".uproject" else root
