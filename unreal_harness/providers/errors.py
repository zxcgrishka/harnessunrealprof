"""Provider errors shared across planning and transport."""


class ProviderError(RuntimeError):
    """Raised when a model response is unavailable or not a safe plan."""


class PlanningFailure(ProviderError):
    """No native action was submitted; the host may choose a different approach."""

    def __init__(self, message, stage="step"):
        self.stage = stage
        self.category = stage if stage in {'context_limit', 'output_length', 'timeout', 'cancelled', 'permissions', 'refusal', 'unknown_execution'} else 'schema_validation'
        super().__init__(message)
