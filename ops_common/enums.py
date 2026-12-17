"""Stable enums shared by the operations platform.

They are deliberately string-backed so they can be stored in JSON audit
payloads and compared across app boundaries without importing model classes.
"""
from __future__ import annotations

from django.db import models


class RiskClass(models.TextChoices):
    LOW = 'low', 'Low'
    MEDIUM = 'medium', 'Medium'
    HIGH = 'high', 'High'
    CRITICAL = 'critical', 'Critical'

    @classmethod
    def rank(cls, value: str) -> int:
        order = {
            cls.LOW: 0,
            cls.MEDIUM: 1,
            cls.HIGH: 2,
            cls.CRITICAL: 3,
        }
        return order.get(value, 0)

    @classmethod
    def at_least(cls, value: str, minimum: str) -> bool:
        return cls.rank(value) >= cls.rank(minimum)


class AutonomyLevel(models.TextChoices):
    READ_ONLY = 'read_only', 'Read only'
    DRAFT_ONLY = 'draft_only', 'Draft only'
    APPROVAL_REQUIRED = 'approval_required', 'Approval required'
    BOUNDED_AUTONOMY = 'bounded_autonomy', 'Bounded autonomy'


class ProposalStatus(models.TextChoices):
    DRAFT = 'draft', 'Draft'
    SUBMITTED = 'submitted', 'Submitted for approval'
    APPROVED = 'approved', 'Approved'
    REJECTED = 'rejected', 'Rejected'
    WITHDRAWN = 'withdrawn', 'Withdrawn'
    EXPIRED = 'expired', 'Expired'
    EXECUTING = 'executing', 'Executing'
    COMPLETED = 'completed', 'Completed'
    FAILED = 'failed', 'Failed'


class ExecutionDispatchStatus(models.TextChoices):
    """Mutable state of one immutable execution intent."""

    PLANNED = 'planned', 'Planned'
    DISPATCHING = 'dispatching', 'Dispatching'
    DISPATCHED = 'dispatched', 'Dispatched'
    SUCCEEDED = 'succeeded', 'Succeeded'
    FAILED = 'failed', 'Failed'
    UNCERTAIN = 'uncertain', 'Outcome uncertain'


class ApprovalDecision(models.TextChoices):
    APPROVE = 'approve', 'Approve'
    REJECT = 'reject', 'Reject'


class ActorType(models.TextChoices):
    AI = 'ai', 'AI service principal'
    HUMAN = 'human', 'Human'
    SYSTEM = 'system', 'System'


class InvocationStatus(models.TextChoices):
    SUCCESS = 'success', 'Success'
    ERROR = 'error', 'Error'
    BLOCKED = 'blocked', 'Blocked by policy'


class FailureCategory(models.TextChoices):
    """Closed vocabulary for execution-failure analysis."""

    NETWORK_CONNECTIVITY = 'network_connectivity', 'Network connectivity'
    AUTHENTICATION_AUTHORIZATION = 'authentication_authorization', 'Authentication / authorization'
    INVALID_CONFIGURATION = 'invalid_configuration', 'Invalid configuration'
    EXTERNAL_SERVICE = 'external_service', 'External service'
    BROWSER_EXECUTION = 'browser_execution', 'Browser execution'
    TIMEOUT = 'timeout', 'Timeout'
    UNKNOWN = 'unknown', 'Unknown / insufficient evidence'


class ConfidenceLevel(models.TextChoices):
    """Validated, coarse confidence levels for advisory output."""

    LOW = 'low', 'Low'
    MEDIUM = 'medium', 'Medium'
    HIGH = 'high', 'High'
