"""Durable per-action state transitions for the Phase 5.1 safety layer.

These helpers are deliberately small. They reuse the execution-level CAS and
ownership model: every transition is a conditional ``UPDATE ... WHERE`` that
checks both the observed state and the worker token. This works on SQLite as
well as PostgreSQL, where ``select_for_update()`` would be a no-op.

No request body, credential, recipient address or full URL is persisted here.
"""

from __future__ import annotations

import hashlib
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from ..models import ActionExecution
from ..security.redaction import redact_mapping

REVIEW_STATES = frozenset({'outcome_unknown', 'needs_review'})
UNRESOLVED_STATES = frozenset({'running', 'outcome_unknown', 'needs_review'})
AMBIGUOUS_CLASSIFICATIONS = frozenset({'post_send_unknown', 'worker_lost'})


def action_key_for(execution, step: dict[str, Any]) -> str:
    """Stable, non-sensitive identifier for one logical action."""
    version_id = execution.workflow_version_id or 0
    return f'v{version_id}:{step["index"]}:{step["type"]}'[:128]


def idempotency_key_for(execution, step: dict[str, Any]) -> str:
    """Derive a stable key that survives duplicate deliveries and retries."""
    material = '|'.join((
        str(execution.execution_key),
        str(execution.workflow_version_id or 0),
        str(step['index']),
        str(step['type']),
    )).encode('utf-8')
    return 'act-' + hashlib.sha256(material).hexdigest()[:60]


def ensure_action_states(
    execution,
    steps: list[dict[str, Any]],
    *,
    completed_steps: set[int] | None = None,
    step_results: list[dict[str, Any]] | None = None,
) -> dict[int, ActionExecution]:
    """Create or load one durable record per logical step.

    Pre-Phase-5.1 executions may already have a ``result.completed_steps``
    checkpoint but no action rows. Those rows are seeded as ``succeeded`` so
    recovery and retries continue to skip them.
    """
    completed_steps = completed_steps or set()
    details = {
        int(item.get('step')): item
        for item in (step_results or [])
        if isinstance(item, dict) and str(item.get('step', '')).isdigit()
    }
    records: dict[int, ActionExecution] = {}
    for step in steps:
        index = int(step['index'])
        completed = index in completed_steps
        defaults = {
            'workflow_version_id': execution.workflow_version_id,
            'action_key': action_key_for(execution, step),
            'action_type': str(step['type'])[:64],
            'attempt': 1 if completed else 0,
            'idempotency_key': idempotency_key_for(execution, step),
            'state': 'succeeded' if completed else 'pending',
            'started_at': execution.started_at if completed else None,
            'completed_at': execution.completed_at if completed else None,
            'result_metadata': redact_mapping(details.get(index, {})) if completed else {},
        }
        try:
            record, _ = ActionExecution.objects.get_or_create(
                execution=execution,
                action_index=index,
                defaults=defaults,
            )
        except IntegrityError:
            # A duplicate delivery won the get_or_create race; load the winner.
            record = ActionExecution.objects.get(execution=execution, action_index=index)
        if completed and record.state == 'pending':
            ActionExecution.objects.filter(pk=record.pk, state='pending').update(
                state='succeeded',
                attempt=1,
                started_at=defaults['started_at'],
                completed_at=defaults['completed_at'],
                result_metadata=defaults['result_metadata'],
            )
            record.refresh_from_db()
        records[index] = record
    return records


def begin_action(
    record: ActionExecution,
    worker_token: str,
    *,
    metadata: dict[str, Any] | None = None,
) -> tuple[ActionExecution, str | None]:
    """Atomically move pending/failed -> running for the owning worker."""
    record.refresh_from_db()
    if record.state == 'succeeded':
        return record, 'skip'
    if record.state in REVIEW_STATES:
        return record, 'review'
    if record.state == 'running':
        return record, 'running'

    now = timezone.now()
    clean_metadata = redact_mapping(metadata or {})
    updated = ActionExecution.objects.filter(
        pk=record.pk,
        state=record.state,
        worker_token=record.worker_token,
    ).update(
        state='running',
        worker_token=worker_token,
        attempt=F('attempt') + 1,
        started_at=now,
        completed_at=None,
        failure_classification='',
        failure_code='',
        result_metadata=clean_metadata,
    )
    record.refresh_from_db()
    if updated:
        return record, None
    return record, record.state if record.state != 'pending' else 'conflict'


def complete_action(
    record: ActionExecution,
    worker_token: str,
    metadata: dict[str, Any],
) -> bool:
    """Atomically mark an action succeeded. False means ownership was lost."""
    return bool(
        ActionExecution.objects.filter(
            pk=record.pk, state='running', worker_token=worker_token,
        ).update(
            state='succeeded',
            completed_at=timezone.now(),
            failure_classification='',
            failure_code='',
            result_metadata=redact_mapping(metadata),
        )
    )


def fail_action(
    record: ActionExecution,
    worker_token: str,
    *,
    code: str,
    classification: str,
    metadata: dict[str, Any] | None = None,
) -> ActionExecution | None:
    """Record a bounded failure or an ambiguous external outcome.

    A ``failed`` action is finished for the current worker but remains eligible
    for a bounded retry. Its lease is released inside the same ownership-guarded
    UPDATE, so a replacement worker can acquire it only after the old worker's
    token is invalidated. Ambiguous outcomes keep their token and are never
    auto-retried; operator confirmation is still the only way to reset them.
    """
    state = 'outcome_unknown' if classification in AMBIGUOUS_CLASSIFICATIONS else 'failed'
    values = {
        'state': state,
        'completed_at': timezone.now(),
        'failure_classification': classification[:32],
        'failure_code': str(code or '')[:64],
        'result_metadata': redact_mapping(metadata or {}),
    }
    if state == 'failed':
        values['worker_token'] = ''
    updated = ActionExecution.objects.filter(
        pk=record.pk, state='running', worker_token=worker_token,
    ).update(**values)
    if not updated:
        return None
    record.refresh_from_db()
    return record


def invalidate_failed_action_leases(execution_id: int, *, expected_worker_token: str) -> int:
    """Release leases left on legacy ``failed`` action rows by a lost worker.

    Recovery uses this only after it has conditionally revoked the execution's
    lease. The action UPDATE is also conditional: it touches only ``failed``
    rows carrying the exact token being invalidated. Running, succeeded,
    ``outcome_unknown`` and ``needs_review`` rows are never unlocked here.
    """
    return ActionExecution.objects.filter(
        execution_id=execution_id,
        state='failed',
        worker_token=expected_worker_token,
    ).exclude(worker_token='').update(worker_token='')


def escalate_to_review(
    record: ActionExecution,
    *,
    code: str,
    classification: str,
    reason: str,
) -> bool:
    """Move an unresolved action to ``needs_review`` without replaying it."""
    metadata = dict(record.result_metadata or {})
    if metadata.get('review_reason') != reason:
        metadata['review_reason'] = reason
    updated = ActionExecution.objects.filter(
        pk=record.pk,
        state__in={'running', 'outcome_unknown'},
    ).update(
        state='needs_review',
        failure_classification=classification[:32],
        failure_code=str(code or '')[:64],
        result_metadata=redact_mapping(metadata),
    )
    if updated:
        record.refresh_from_db()
    return bool(updated)


def unresolved_actions(execution_id: int):
    return ActionExecution.objects.filter(
        execution_id=execution_id,
        state__in=UNRESOLVED_STATES,
    ).order_by('action_index')


def review_actions(execution_id: int):
    return ActionExecution.objects.filter(
        execution_id=execution_id,
        state__in=REVIEW_STATES,
    ).order_by('action_index')


def promote_completed_action_metadata(record: ActionExecution, metadata: dict[str, Any]) -> None:
    """Attach later sanitized metadata without weakening a succeeded state."""
    merged = dict(record.result_metadata or {})
    merged.update(redact_mapping(metadata))
    ActionExecution.objects.filter(pk=record.pk, state='succeeded').update(
        result_metadata=redact_mapping(merged)
    )


def prepare_operator_retry(
    execution_id: int,
    *,
    operator: str,
    retry_number: int,
) -> list[int]:
    """Reset only non-succeeded actions after explicit operator confirmation.

    This is deliberately separate from ordinary recovery. A confirmed operator
    accepts the risk of repeating an external side effect; a crashed worker or
    broker must never make that decision. Succeeded action rows are never
    touched, and the stable idempotency key is preserved.
    """
    reset_ids: list[int] = []
    records = ActionExecution.objects.filter(
        execution_id=execution_id,
        state__in={'failed', 'outcome_unknown', 'needs_review'},
    ).order_by('action_index')
    for record in records:
        previous_state = record.state
        metadata = dict(record.result_metadata or {})
        metadata.update({
            'operator_retried': True,
            'operator': str(operator)[:200],
            'retry_number': int(retry_number),
            'previous_state': previous_state,
        })
        updated = ActionExecution.objects.filter(
            pk=record.pk,
            state=previous_state,
        ).update(
            state='pending',
            worker_token='',
            started_at=None,
            completed_at=None,
            failure_classification='',
            failure_code='',
            result_metadata=redact_mapping(metadata),
        )
        if updated:
            reset_ids.append(record.pk)
    return reset_ids
