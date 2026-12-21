"""Self-contained contract shared with the embedded editor executor."""
from .action_contract import ACTION_METADATA, validate_document, is_mutating
from .identity import command_key, completed_mutations

__all__ = ["ACTION_METADATA", "validate_document", "is_mutating", "command_key", "completed_mutations"]
