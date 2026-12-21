"""Agent-facing interfaces for the Unreal Codex Harness."""
from importlib import import_module

# Keep the public SDK available without loading an engine or transport when
# embedding just the scheduler. No aliases for private implementation modules.
_PUBLIC = {
    "AgentRun": ".execution.single_pass", "TaskAgent": ".session.agent",
    "ProjectMemory": ".memory.store", "MemoryStoreError": ".memory.store",
    "Hooks": ".hooks", "HookError": ".hooks", "CodecError": ".unreal.contracts.codec",
    "FileExecutionTransport": ".execution.transport", "UnrealExecutionError": ".execution.transport",
    **{name: ".unreal.contracts.codec" for name in
       ("encode", "require_enum", "require_struct", "require_typed_reference")},
}
__all__ = list(_PUBLIC)


def __getattr__(name):
    if name not in _PUBLIC:
        raise AttributeError(name)
    return getattr(import_module(_PUBLIC[name], __name__), name)
