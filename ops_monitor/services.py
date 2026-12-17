"""Monitoring services over the canonical automation execution ledger."""
from __future__ import annotations

from ops_common.exceptions import OpsError

from .interfaces import ExecutionSnapshot
from .models import ExecutionObservation, IncidentLink, OutcomeRecord

_LEGACY_APP_LABEL = 'rpa_dashboard'


class LegacyExecutionSource(OpsError):
    """Raised when a caller tries to use a simulated legacy run as truth."""


def assert_canonical_execution(execution) -> None:
    """Reject anything that is not an ``automation.AutomationExecution``."""
    meta = getattr(getattr(execution, '_meta', None), 'app_label', '')
    if meta == _LEGACY_APP_LABEL:
        raise LegacyExecutionSource('legacy simulated rpa_dashboard runs are not execution truth')
    if meta != 'automation':
        raise LegacyExecutionSource('only automation.AutomationExecution may be observed')


def observe_execution(execution) -> ExecutionObservation:
    """Create or refresh the observation for one canonical execution."""
    assert_canonical_execution(execution)
    snapshot = ExecutionSnapshot.from_execution(execution)
    observation, _ = ExecutionObservation.objects.update_or_create(
        execution_id=snapshot.execution_id,
        defaults={
            'workflow_id': snapshot.workflow_id,
            'tenant_id': snapshot.tenant_id,
            'status': snapshot.status,
            'failure_code': snapshot.failure_code,
            'attempt_count': snapshot.attempt_count,
            'execution_context': snapshot.execution_context,
        },
    )
    return observation


def record_outcome(*, execution=None, proposal=None, outcome: str, metrics=None, correlation_id: str = '') -> OutcomeRecord:
    if execution is not None:
        assert_canonical_execution(execution)
    return OutcomeRecord.objects.create(
        execution=execution,
        proposal=proposal,
        outcome=outcome,
        metrics=metrics or {},
        correlation_id=str(correlation_id or '')[:64],
    )


def link_incident(*, execution, incident, reason: str = '') -> IncidentLink:
    assert_canonical_execution(execution)
    link, _ = IncidentLink.objects.get_or_create(
        execution=execution,
        incident=incident,
        defaults={'reason': str(reason or '')[:255]},
    )
    return link
