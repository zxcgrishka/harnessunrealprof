"""Pure transforms over fresh editor evidence, without model-selected file paths."""
from hashlib import sha256
import json
from pathlib import Path

from . import wasm as wasm_tools


class ToolSet:
    def __init__(self, paths):
        if not 1 <= len(paths) <= 4:
            raise ValueError('Choose between one and four observation tools')
        self.tools = [(Path(p).absolute(), wasm_tools._load(p)) for p in paths]
        self.cache = {}

    def observe(self, state):
        if state['revision'] in self.cache:
            return self.cache[state['revision']]
        rows = [dict(action=r['action'], targets=r['targets'], data=r['data'])
                for r in state['observations'] if r['current']]
        if not rows:
            return []
        results = []
        for path, source in self.tools:
            record = dict(name=path.stem, digest=sha256(source).hexdigest(), trusted=False)
            try:
                data = wasm_tools._execute(source, dict(observations=rows[-8:], truncated=len(rows) > 8))
                if len(json.dumps(data, ensure_ascii=False)) > 1500:
                    raise ValueError('Tool output too large for planning')
                record['observation'] = data
            except (OSError, ValueError) as exc:
                record['error'] = str(exc)[:240]
            results.append(record)
        self.cache = {state['revision']: results}
        return results
