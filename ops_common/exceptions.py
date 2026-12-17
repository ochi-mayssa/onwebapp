"""Exception hierarchy for the internal operations platform.

Messages are intentionally safe to show to an operator.  They must never
contain secrets, raw prompts, tenant records, or provider responses.
"""
from __future__ import annotations


class OpsError(Exception):
    """Base class for all operations-platform errors."""


class SchemaValidationError(OpsError):
    def __init__(self, errors: list[str]):
        self.errors = errors or ['schema validation failed']
        super().__init__('; '.join(self.errors))


class ToolError(OpsError):
    """Base class for tool registry failures."""


class ToolNotFound(ToolError):
    pass


class ToolAccessDenied(ToolError):
    pass


class ToolValidationError(ToolError):
    pass


class ToolExecutionError(ToolError):
    pass


class ToolRegistrationError(ToolError):
    pass


class GovernanceError(OpsError):
    """Base class for governance and identity failures."""


class PrincipalAuthenticationError(GovernanceError):
    pass


class KillSwitchBlocked(GovernanceError):
    pass


class ApprovalError(GovernanceError):
    pass


class AuditEventImmutable(GovernanceError):
    pass


class BudgetExceeded(OpsError):
    pass


class ProviderNotConfigured(OpsError):
    pass


class ProviderError(OpsError):
    pass


class AnalysisValidationError(OpsError):
    """Raised when model output is structurally valid but not evidence-backed."""


class ExecutionPolicyError(OpsError):
    """Raised when a proposal is not eligible for the governed execution bridge."""


class ExecutionIntentImmutable(OpsError):
    """Raised when an immutable execution intent would be changed or deleted."""


class ExecutionDispatchError(OpsError):
    """Raised when an approved proposal cannot be safely dispatched."""


class ExecutionDispatchUncertain(ExecutionDispatchError):
    """Raised when a dispatch result cannot be classified as success or failure."""
