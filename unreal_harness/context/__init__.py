"""Context layer public interface, compatible with the original module."""
from .fragments import PINNED, PRIORITIES, deduplicate_context
from .budget import ContextBudgetExceeded, ContextSnapshot, context_limits
from .manager import ContextManager
from .history import SessionCompactor, knowledge_scope
