"""Hook event contracts shared by the runtime and command providers."""
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

@dataclass(frozen=True)
class HookEvent:
    name: str
    payload: Mapping[str, Any]


@dataclass(frozen=True)
class HookDecision:
    allow: bool = True
    reason: str = ''


class HookProvider(Protocol):
    def dispatch(self, event, payload, *, record, remaining=None, best_effort=False):
        ...


EVENT_ALIASES = {
    'before_model_call': 'before_llm_request',
    'after_model_call': 'after_llm_response',
    'before_tool_call': 'before_action',
    'after_tool_call': 'after_action',
    'session_error': 'on_error',
}


def canonical_event(event):
    return EVENT_ALIASES.get(event, event)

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
