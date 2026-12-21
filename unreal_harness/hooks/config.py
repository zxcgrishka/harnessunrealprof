"""Validate explicitly selected local hook configurations."""
import copy
import json
import math
from pathlib import Path
from .types import EVENTS, canonical_event

def validate_entries(entries):
    entries = copy.deepcopy(list(entries))
    names = set()
    for entry in entries:
        if isinstance(entry, dict) and isinstance(entry.get('event'), str):
            entry['event'] = canonical_event(entry['event'])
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
    if len(entries) > 32:
        raise ValueError("At most 32 hooks are allowed")

    return entries

def read_config(path):
    path = Path(path).expanduser().resolve()
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(config, dict) or set(config) != {"version", "hooks"} or type(config["version"]) is not int or config["version"] != 1 or not isinstance(config["hooks"], list):
        raise ValueError("Hook config must contain version: 1 and hooks: []")
    return path, validate_entries(config["hooks"])
