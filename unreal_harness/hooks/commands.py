"""Bounded argv command execution without a shell or inherited secrets."""
import json
import os
import subprocess
import tempfile
from .types import HookError
from .redaction import sanitize

def execute(argv, payload, timeout, *, cwd=None):
    # Spool output so a verbose helper does not exhaust host memory.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        completed = subprocess.run(argv, input=(json.dumps(sanitize(payload), ensure_ascii=False) + "\n").encode("utf-8"),
                                   stdout=stdout, stderr=stderr, cwd=cwd, timeout=timeout, shell=False,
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
