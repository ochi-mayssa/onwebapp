"""Stable snapshot contract for consumers of execution monitoring."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ExecutionSnapshot:
    execution_id: int
    workflow_id: int
    tenant_id: int | None
    status: str
    failure_code: str
    attempt_count: int
    execution_context: str

    @classmethod
    def from_execution(cls, execution) -> 'ExecutionSnapshot':
        return cls(
            execution_id=execution.pk,
            workflow_id=execution.workflow_id,
            tenant_id=execution.client_id,
            status=execution.status,
            failure_code=execution.failure_code or '',
            attempt_count=int(execution.attempt_count or 0),
            execution_context=execution.execution_context or '',
        )
