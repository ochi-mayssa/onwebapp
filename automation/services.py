"""Service-layer bridges between workload items and the automation engine.

This module deliberately contains no signals or automatic triggers. Manual
execution code may call :func:`create_internal_execution` when an operator
chooses to run eligible work; the existing engine remains responsible for
idempotency, billing, logging and dispatch.
"""
from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import transaction

from workload.permissions import is_global_manager

from .execution.action_state import REVIEW_STATES, prepare_operator_retry
from .execution.actions import BROWSER_ACTION_TYPES, workflow_uses_browser_actions
from .execution.engine import (
    _failure_entry,
    _max_attempts,
    dispatch_execution,
    enqueue_workflow_execution,
    write_execution_log,
)
from .execution.errors import ExecutionRejected
from .models import ActionExecution, AutomationExecution, AutomationWorkflow


SIDE_EFFECT_CONFIRMATION = 'I understand this may repeat an external side effect.'

# Only transport-level failures may be resumed. These are exactly the codes the
# engine itself treats as retryable, so an operator retry cannot turn a
# validation/configuration error into a loop.
#
# Caveat: a checkpoint records a *completed* step only. The failed step is
# replayed. Email delivery may be partially delivered and an HTTP POST may have
# been processed before the transport error, even with the idempotency key.
# These codes are therefore allowed only under the bounded operator policy and
# never for browser workflows. See docs/PHASE5_PRODUCTION_READINESS.md.
RETRYABLE_FAILURE_CODES = frozenset({
    # Historical codes remain eligible for executions created before 5.1.
    'email_delivery_failed',
    'http_transport_error',
    'http_retryable_status',
    'execution_timeout',
    # Ambiguous outcomes are operator-only and always require confirmation.
    'email_delivery_outcome_unknown',
    'http_outcome_unknown',
    'action_outcome_unknown',
})


def max_operator_retries() -> int:
    """Hard cap on manual retries per execution (independent of engine budget)."""
    try:
        return max(0, int(getattr(settings, 'AUTOMATION_MAX_OPERATOR_RETRIES', 2)))
    except (TypeError, ValueError):
        return 2


def retry_risk(execution: AutomationExecution | None) -> dict[str, Any]:
    """Describe the side-effect risk of an operator retry.

    This is server-side policy, not a UI hint. A legacy execution without
    action rows is treated as risky because its checkpoint cannot prove which
    external call failed.
    """
    uncertain = False
    risky = False
    if execution is not None:
        pending = list(
            ActionExecution.objects.filter(
                execution=execution,
                state__in={'failed', 'outcome_unknown', 'needs_review'},
            )
        )
        uncertain = any(record.state in REVIEW_STATES for record in pending)
        for record in pending:
            metadata = record.result_metadata if isinstance(record.result_metadata, dict) else {}
            method = str(metadata.get('http_method') or '').upper()
            if (
                record.action_type == 'email'
                or record.action_type in BROWSER_ACTION_TYPES
                or (record.action_type == 'http_request' and method not in {'GET', 'HEAD'})
            ):
                risky = True
                break
        if not pending:
            risky = True

    warning = ''
    if uncertain:
        warning = (
            'At least one external action has an unknown outcome. Retrying may '
            'repeat an email, HTTP request, or browser side effect. Verify the '
            'external system before confirming.'
        )
    elif risky:
        warning = (
            'This retry may repeat an email or mutating external request. The '
            'stable action key is only deduplicated when the provider supports '
            'idempotency; verify the external system before confirming.'
        )
    return {
        'requires_confirmation': bool(risky or uncertain),
        'uncertain_outcome': bool(uncertain),
        'warning': warning,
        'confirmation_text': SIDE_EFFECT_CONFIRMATION,
    }


def retry_blockers(execution: AutomationExecution | None) -> str | None:
    """Return a safe reason why an execution cannot be retried, or None.

    Retries resume the *same* execution: the engine's ``result.completed_steps``
    checkpoint skips actions that already succeeded. Browser workflows are
    excluded because their click/fill actions are deliberately non-idempotent.
    """
    if execution is None:
        return 'Execution does not exist.'
    if execution.execution_context != AutomationExecution.CONTEXT_INTERNAL:
        return 'Only internal RPA executions can be retried here.'
    if execution.status not in {'failed', 'timed_out'}:
        return 'Only failed or timed-out executions are eligible for retry.'
    version = execution.workflow_version
    if version is None:
        return 'The execution has no recorded approved version.'
    if version.workflow_id != execution.workflow_id or not version.approved:
        return 'The recorded workflow version is not approved for this workflow.'
    if workflow_uses_browser_actions(version.config or {}):
        return (
            'Browser workflows cannot be retried here: browser actions are '
            'non-idempotent. Create a new execution after reviewing the workflow.'
        )
    if execution.failure_code not in RETRYABLE_FAILURE_CODES:
        return (
            'This failure is not a transient transport failure. Fix the '
            'configuration and create a new execution instead.'
        )
    if _max_attempts() < 2:
        return 'Retries are disabled by the current execution policy.'
    if execution.operator_retry_count >= max_operator_retries():
        return (
            f'Manual retry limit reached ({execution.operator_retry_count}/'
            f'{max_operator_retries()}). Create a new execution after review.'
        )
    return None


def _require_staff(user, *, label: str) -> None:
    if not is_global_manager(user):
        raise ExecutionRejected(
            f'{label} must be an authorized OnWebApp staff user.',
            code='staff_required',
        )


def create_internal_execution(
    *,
    work_item,
    requested_by,
    workflow: AutomationWorkflow | None = None,
    operator=None,
    payload: dict[str, Any] | None = None,
    execution_key: str | None = None,
    dispatch: bool = True,
) -> tuple[AutomationExecution, bool]:
    """Prepare a staff-operated execution for an automation-eligible WorkItem.

    The service validates eligibility, client/workflow ownership and staff
    authorization before delegating to the existing engine. No automatic
    trigger is registered here.
    """
    _require_staff(requested_by, label='The requesting user')

    if not getattr(work_item, 'automation_eligible', False):
        raise ExecutionRejected(
            'Work item is not automation eligible.',
            code='work_item_not_eligible',
        )

    workflow = workflow or getattr(work_item, 'automation_workflow', None)
    if workflow is None:
        raise ExecutionRejected(
            'Work item has no automation workflow.',
            code='workflow_required',
        )
    linked_workflow_id = getattr(work_item, 'automation_workflow_id', None)
    if linked_workflow_id and linked_workflow_id != workflow.pk:
        raise ExecutionRejected(
            'Work item is linked to a different workflow.',
            code='work_item_workflow_mismatch',
        )

    client = getattr(work_item, 'client', None) or workflow.customer
    if client is None:
        raise ExecutionRejected('Client could not be resolved.', code='client_required')
    if getattr(work_item, 'client_id', None) and work_item.client_id != client.pk:
        raise ExecutionRejected(
            'Work item belongs to a different client.',
            code='tenant_mismatch',
        )
    if workflow.customer_id != client.pk:
        raise ExecutionRejected(
            'Workflow does not belong to the work item client.',
            code='tenant_mismatch',
        )

    operator = operator or requested_by
    _require_staff(operator, label='The assigned operator')

    key = execution_key or f'work-item-{work_item.pk}-workflow-{workflow.pk}'
    return enqueue_workflow_execution(
        workflow,
        context=AutomationExecution.CONTEXT_INTERNAL,
        client=client,
        requested_by=requested_by,
        operator=operator,
        work_item=work_item,
        payload=payload,
        execution_key=key,
        dispatch=dispatch,
    )


def retry_internal_execution(
    *,
    execution: AutomationExecution,
    requested_by,
    confirmation: str | None = None,
) -> tuple[AutomationExecution, bool]:
    """Resume an eligible internal execution under a fresh bounded budget.

    The execution row is reset atomically (compare-and-swap on status) and
    re-dispatched through the existing engine. Completed steps remain in
    ``result`` so they are skipped; no new execution row or usage charge is
    created. Every retry is recorded in ``ExecutionLog``.

    Raises ``ExecutionRejected`` when the caller is not staff, the execution is
    ineligible, or the dispatch queue is unavailable (the row stays queued).
    """
    _require_staff(requested_by, label='The requesting user')

    blocker = retry_blockers(execution)
    if blocker:
        raise ExecutionRejected(blocker, code='retry_not_eligible')

    risk = retry_risk(execution)
    if risk['requires_confirmation'] and str(confirmation or '').strip() != SIDE_EFFECT_CONFIRMATION:
        raise ExecutionRejected(risk['warning'], code='retry_confirmation_required')

    with transaction.atomic():
        locked = AutomationExecution.objects.select_for_update().get(pk=execution.pk)
        # Re-check inside the lock: another operator or worker may have moved it.
        blocker = retry_blockers(locked)
        if blocker:
            raise ExecutionRejected(blocker, code='retry_not_eligible')

        previous = {
            'status': locked.status,
            'failure_code': locked.failure_code,
            'error_message': locked.error_message,
            'attempt_count': locked.attempt_count,
            'started_at': locked.started_at.isoformat() if locked.started_at else None,
            'completed_at': locked.completed_at.isoformat() if locked.completed_at else None,
            'operator_retry_count': locked.operator_retry_count,
        }
        retry_number = locked.operator_retry_count + 1
        retryable_action_ids = list(
            ActionExecution.objects.filter(
                execution=locked,
                state__in={'failed', 'outcome_unknown', 'needs_review'},
            ).values_list('pk', flat=True)
        )
        history = locked.failure_history if isinstance(locked.failure_history, list) else []
        history.append(_failure_entry(
            'operator_retry',
            locked.failure_code,
            locked.error_message or 'Operator retry requested.',
            attempt=locked.attempt_count,
            operator=str(getattr(requested_by, 'username', 'unknown'))[:200],
            retry_number=str(retry_number),
            side_effect_confirmed='yes' if risk['requires_confirmation'] else 'not_required',
            actions=str(len(retryable_action_ids)),
        ))
        # CAS on the observed status is the real concurrency guard: it is a
        # single UPDATE ... WHERE and works even where row locks are a no-op.
        changed = AutomationExecution.objects.filter(
            pk=locked.pk,
            status=locked.status,
        ).update(
            status='queued',
            attempt_count=0,
            current_step=0,
            started_at=None,
            completed_at=None,
            next_retry_at=None,
            duration_seconds=0.0,
            worker_token='',
            dispatch_failed=False,
            failure_history=history[-20:],
            operator_retry_count=retry_number,
            # failure_code/error_message deliberately retained for audit.
        )
        if not changed:
            raise ExecutionRejected(
                'Execution changed while retrying; reload and try again.',
                code='retry_conflict',
            )
        # Only after the execution CAS succeeds. Completed actions stay
        # succeeded; uncertain/failed actions become pending under the explicit
        # operator confirmation captured above.
        reset_action_ids = prepare_operator_retry(
            locked.pk,
            operator=str(getattr(requested_by, 'username', 'unknown'))[:200],
            retry_number=retry_number,
        )
        write_execution_log(
            locked,
            'info',
            'Operator retry scheduled for this execution.',
            {
                'event': 'operator_retry',
                'operator': getattr(requested_by, 'username', 'unknown'),
                'previous': previous,
                'fresh_attempt_limit': _max_attempts(),
                'retry_number': retry_number,
                'retry_limit': max_operator_retries(),
                'side_effect_confirmed': risk['requires_confirmation'],
                'uncertain_outcome': risk['uncertain_outcome'],
                'reset_action_ids': reset_action_ids,
            },
        )
        locked.refresh_from_db()
        result = locked

    try:
        dispatch_execution(result.pk)
    except Exception as exc:  # pragma: no cover - queue outage path
        AutomationExecution.objects.filter(pk=result.pk, status='queued').update(dispatch_failed=True)
        write_execution_log(
            result,
            'error',
            'Operator retry could not be dispatched; execution remains queued.',
            {'event': 'operator_retry_dispatch_failed', 'error_type': type(exc).__name__},
        )
        raise ExecutionRejected('Execution queue is unavailable.', code='queue_unavailable') from exc

    return result, True
