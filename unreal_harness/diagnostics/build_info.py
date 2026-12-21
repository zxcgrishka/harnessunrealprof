"""Identify the loaded host revision in the CLI and task audit."""
import hashlib
from pathlib import Path


def _identity():
    root = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted([*root.rglob('*.py'), *root.glob('prompts/*.md')]):
        digest.update(path.relative_to(root).as_posix().encode('utf-8'))
        digest.update(path.read_bytes())
    return {'build': digest.hexdigest()[:12], 'package_path': str(root)}


# Capture once at process import: later edits on disk do not imply hot reload.
HOST_BUILD = _identity()
