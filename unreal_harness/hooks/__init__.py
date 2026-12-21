"""Hook layer with stable imports for existing callers."""
from .types import EVENTS, EVENT_REGISTRY, HookError, HookEvent, HookDecision, HookProvider
from .approval import _receipt_dir, verify_saved_hooks
from .manager import Hooks, HookManager

__all__ = ["Hooks", "HookManager", "HookError", "EVENTS", "EVENT_REGISTRY", "verify_saved_hooks"]
