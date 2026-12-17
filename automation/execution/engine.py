"""Bounded, idempotent workflow execution engine.

The engine deliberately stays small and deterministic:

1. a trigger reserves quota and creates an ``AutomationExecution`` atomically;
2. a Celery (or explicitly configured inline) task calls ``run_execution``;
3. steps are read from an approved registry and executed in order;
4. completed steps are checkpointed so a retry does not replay side effects;
5. every log entry is redacted before it reaches the database.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from workload.permissions import is_global_manager

from ..models import (
    ActionExecution,
    AutomationExecution,
    AutomationWorkflow,
    ExecutionLog,
    Subscription,
    UsageRecord,
    WorkflowVersion,
)
from ..security.redaction import redact_mapping, redact_text
from .action_state import (
    REVIEW_STATES,
    begin_action,
    complete_action,
    ensure_action_states,
    escalate_to_review,
    fail_action,
    review_actions,
    unresolved_actions,
)
from .actions import (
    ActionContext,
    get_action,
    safe_action_config_for_log,
    workflow_uses_browser_actions,
)
from .browser import browser_dispatch_allowed, cleanup_action_runtime
from .errors import (
    ActionError,
    AutomationExecutionError,
    BillingRequired,
    ExecutionConfigurationError,
    ExecutionRejected,
    ExecutionTimeout,
    QuotaExceeded,
)

logger = logging.getLogger('automation')

TERMINAL_STATUSES = {'succeeded', 'failed', 'timed_out', 'cancelled'}
DEFAULT_EXECUTION_TIMEOUT = 60
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BACKOFF = 2.0
DEFAULT_MAX_STEPS = 20
DEFAULT_MAX_PAYLOAD_BYTES = 64 * 1024
DEFAULT_STALE_EXECUTION_SECONDS = 900


@dataclass(frozen=True)
class QuotaStatus:
    used: int
    limit: int
    window: str

    @property
    def remaining(self) -> int | None:
        return None if self.limit <= 0 else max(0, self.limit - self.used)

    @property
    def exceeded(self) -> bool:
        return self.limit > 0 and self.used >= self.limit


def usage_window(now=None) -> str:
    return (now or timezone.now()).strftime('%Y-%m')


def active_subscription_for(customer):
    return (
        Subscription.objects.filter(customer=customer, status='active', is_active=True)
        .order_by('-created_at')
        .first()
    )


def quota_status(subscription: Subscription, *, now=None) -> QuotaStatus:
    window = usage_window(now)
    limit = int(subscription.plan.monthly_execution_limit or 0)
    usage = UsageRecord.objects.filter(
        subscription=subscription,
        metric='execution_count',
        usage_window=window,
    ).first()
    return QuotaStatus(used=usage.used_count if usage else 0, limit=limit, window=window)


def internal_subscription_required() -> bool:
    """Business rule for OnWebApp-operated runs.

    Customer automation is *always* billed. Internal RPA may optionally be
    configured to require a subscription, but never bypasses the customer path.
    """
    return bool(getattr(settings, 'AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION', False))


def requires_billing(execution: AutomationExecution) -> bool:
    if execution.execution_context == AutomationExecution.CONTEXT_INTERNAL:
        return internal_subscription_required()
    return True


def resolve_approved_version(
    workflow: AutomationWorkflow,
    version: WorkflowVersion | None = None,
) -> WorkflowVersion:
    """Return the immutable approved version an execution must use."""
    if version is not None:
        if version.workflow_id != workflow.pk:
            raise ExecutionRejected(
                'Workflow version does not belong to this workflow.',
                code='version_workflow_mismatch',
            )
        if not version.approved:
            raise ExecutionRejected(
                'Workflow version is not approved.',
                code='version_not_approved',
            )
        return version

    approved = (
        WorkflowVersion.objects
        .filter(workflow=workflow, approved=True)
        .order_by('-version_number', '-pk')
        .first()
    )
    if approved is None:
        raise ExecutionRejected(
            'An approved workflow version is required before execution.',
            code='approved_version_required',
        )
    return approved


def _require_staff_operator(user, *, label: str) -> None:
    if user is None or not is_global_manager(user):
        raise ExecutionRejected(
            f'{label} must be an authorized OnWebApp staff operator.',
            code='staff_required',
        )


def _validate_execution_scope(
    workflow: AutomationWorkflow,
    *,
    context: str,
    client,
    requested_by,
    operator,
    work_item,
) -> None:
    if context not in dict(AutomationExecution.CONTEXT_CHOICES):
        raise ExecutionRejected('Unknown execution context.', code='invalid_execution_context')
    if client is not None and client.pk != workflow.customer_id:
        raise ExecutionRejected(
            'Execution client does not match the workflow client.',
            code='tenant_mismatch',
        )
    if context == AutomationExecution.CONTEXT_INTERNAL:
        _require_staff_operator(requested_by, label='The requesting user')
        if operator is not None:
            _require_staff_operator(operator, label='The assigned operator')
    if work_item is None:
        return
    if not getattr(work_item, 'automation_eligible', False):
        raise ExecutionRejected(
            'Work item is not automation eligible.',
            code='work_item_not_eligible',
        )
    if work_item.client_id and client is not None and work_item.client_id != client.pk:
        raise ExecutionRejected(
            'Work item belongs to a different client.',
            code='tenant_mismatch',
        )
    if work_item.automation_workflow_id and work_item.automation_workflow_id != workflow.pk:
        raise ExecutionRejected(
            'Work item is linked to a different workflow.',
            code='work_item_workflow_mismatch',
        )


def _validate_browser_execution_policy(
    workflow: AutomationWorkflow,
    version: WorkflowVersion,
    *,
    execution_context: str,
) -> None:
    """Browser actions are staff-only and must never run in a web request."""
    if not workflow_uses_browser_actions(version.config):
        return
    if execution_context != AutomationExecution.CONTEXT_INTERNAL or not workflow.managed_internally:
        raise ExecutionRejected(
            'Browser automation is restricted to staff-managed internal workflows.',
            code='browser_internal_only',
        )
    if not browser_dispatch_allowed():
        raise ExecutionRejected(
            'Browser automation requires Celery dispatch and a dedicated browser worker.',
            code='browser_worker_required',
        )


def _reserve_usage_locked(subscription: Subscription, *, now=None) -> UsageRecord:
    """Increment the quota row while the caller holds a transaction.

    ``0`` means unlimited for plans configured that way. The check and increment
    happen under ``select_for_update`` so concurrent triggers cannot overshoot.
    """
    window = usage_window(now)
    limit = int(subscription.plan.monthly_execution_limit or 0)
    usage, _ = UsageRecord.objects.select_for_update().get_or_create(
        subscription=subscription,
        metric='execution_count',
        usage_window=window,
        defaults={'used_count': 0, 'limit_value': limit},
    )
    if usage.limit_value != limit:
        usage.limit_value = limit
    if limit > 0 and usage.used_count >= limit:
        usage.save(update_fields=['limit_value'])
        raise QuotaExceeded(used=usage.used_count, limit=limit, window=window)
    usage.used_count += 1
    usage.save(update_fields=['used_count', 'limit_value'])
    return usage


def _active_subscription_locked(customer):
    return (
        Subscription.objects.select_for_update()
        .filter(customer=customer, status='active', is_active=True)
        .order_by('-created_at')
        .first()
    )


def _normalise_payload(payload: Any) -> dict[str, Any]:
    if payload in (None, ''):
        return {}
    if not isinstance(payload, dict):
        raise ExecutionRejected('Execution payload must be a JSON object.', code='invalid_payload')
    encoded = repr(payload)
    max_bytes = int(getattr(settings, 'AUTOMATION_MAX_PAYLOAD_BYTES', DEFAULT_MAX_PAYLOAD_BYTES))
    if len(encoded.encode('utf-8')) > max_bytes:
        raise ExecutionRejected('Execution payload is too large.', code='invalid_payload')
    return payload


def enqueue_workflow_execution(
    workflow: AutomationWorkflow,
    *,
    trigger: str = 'manual',
    payload: dict[str, Any] | None = None,
    execution_key: str | None = None,
    dispatch: bool = True,
    context: str | None = None,
    client=None,
    requested_by=None,
    operator=None,
    work_item=None,
    workflow_version: WorkflowVersion | None = None,
) -> tuple[AutomationExecution, bool]:
    """Create (or return) an execution and reserve quota when applicable.

    Returns ``(execution, created)``. Supplying the same ``execution_key`` twice
    returns the original execution without reserving additional usage.

    ``context='customer'`` keeps the existing subscription/quota rules.
    ``context='internal'`` records staff ownership and skips billing unless
    ``AUTOMATION_INTERNAL_REQUIRE_SUBSCRIPTION`` is explicitly enabled.

    Raises ``BillingRequired``/``QuotaExceeded``/``ExecutionRejected`` before any
    execution row is created.
    """
    if workflow.status != 'active':
        raise ExecutionRejected('Workflow is not active.', code='workflow_not_active')
    if trigger not in dict(AutomationExecution.TRIGGER_CHOICES):
        raise ExecutionRejected('Unknown trigger.', code='invalid_trigger')

    execution_context = context or (
        AutomationExecution.CONTEXT_INTERNAL
        if workflow.managed_internally
        else AutomationExecution.CONTEXT_CUSTOMER
    )
    client = client or workflow.customer
    operator = operator or requested_by
    _validate_execution_scope(
        workflow,
        context=execution_context,
        client=client,
        requested_by=requested_by,
        operator=operator,
        work_item=work_item,
    )

    key = (execution_key or uuid.uuid4().hex).strip()
    if not key or len(key) > 128:
        raise ExecutionRejected('Execution key must be 1-128 characters.', code='invalid_execution_key')
    clean_payload = _normalise_payload(payload)

    existing = AutomationExecution.objects.filter(execution_key=key).first()
    if existing:
        conflicting = (
            existing.workflow_id != workflow.id
            or existing.execution_context != execution_context
            or (client is not None and existing.client_id != client.pk)
            or (work_item is not None and existing.work_item_id != work_item.pk)
            or (workflow_version is not None and existing.workflow_version_id != workflow_version.pk)
        )
        if conflicting:
            raise ExecutionRejected(
                'Execution key is already used for a different execution.',
                code='execution_key_conflict',
            )
        return existing, False

    version = resolve_approved_version(workflow, workflow_version)
    _validate_browser_execution_policy(
        workflow,
        version,
        execution_context=execution_context,
    )
    billable = (
        execution_context == AutomationExecution.CONTEXT_CUSTOMER
        or internal_subscription_required()
    )

    try:
        with transaction.atomic():
            subscription = None
            if billable:
                subscription = _active_subscription_locked(client)
                if not subscription or not subscription.is_currently_active:
                    raise BillingRequired('An active subscription is required to execute workflows.')
                _reserve_usage_locked(subscription)
            execution = AutomationExecution.objects.create(
                workflow=workflow,
                workflow_version=version,
                client=client,
                requested_by=requested_by,
                operator=operator,
                work_item=work_item,
                execution_context=execution_context,
                subscription=subscription,
                status='queued',
                trigger=trigger,
                execution_key=key,
                payload=clean_payload,
                usage_count=1 if subscription else 0,
            )
    except IntegrityError:
        # Concurrent duplicate key: return the winner without double-counting usage.
        existing = AutomationExecution.objects.filter(execution_key=key).first()
        if existing:
            conflicting = (
                existing.workflow_id != workflow.id
                or existing.execution_context != execution_context
                or (client is not None and existing.client_id != client.pk)
                or (work_item is not None and existing.work_item_id != work_item.pk)
                or existing.workflow_version_id != version.pk
            )
            if conflicting:
                raise ExecutionRejected(
                    'Execution key is already used for a different execution.',
                    code='execution_key_conflict',
                )
            return existing, False
        raise

    if dispatch:
        try:
            dispatch_execution(execution.pk)
        except Exception:
            # The queued row is committed. Mark the publish failure so the
            # recovery command can dispatch it; otherwise it would be stranded.
            AutomationExecution.objects.filter(
                pk=execution.pk, status='queued',
            ).update(dispatch_failed=True)
            _log(
                execution.pk, 'error',
                'Execution was queued but could not be dispatched; recovery will retry.',
                {'event': 'dispatch_failed'},
            )
            logger.exception('Could not dispatch execution %s', execution.pk)
            raise ExecutionRejected('Execution queue is unavailable.', code='queue_unavailable')
    return execution, True


def dispatch_execution(execution_id: int) -> None:
    mode = str(getattr(settings, 'AUTOMATION_EXECUTION_MODE', 'inline')).lower()
    if mode not in {'celery', 'inline'}:
        raise ExecutionRejected('AUTOMATION_EXECUTION_MODE must be celery or inline.', code='queue_unavailable')

    # A successful publish attempt clears a previous dispatch failure marker.
    AutomationExecution.objects.filter(
        pk=execution_id, status='queued', dispatch_failed=True,
    ).update(dispatch_failed=False)

    execution = (
        AutomationExecution.objects
        .select_related('workflow', 'workflow_version')
        .filter(pk=execution_id)
        .first()
    )
    version_config = getattr(execution.workflow_version, 'config', {}) if execution else {}
    is_browser = workflow_uses_browser_actions(version_config)

    if mode == 'celery':
        from ..tasks import execute_workflow_task

        if is_browser:
            queue = str(getattr(settings, 'AUTOMATION_BROWSER_QUEUE', 'browser') or 'browser')
            # Reuse the approved task entry point, but route browser work only
            # to the dedicated browser worker queue.
            execute_workflow_task.apply_async(args=(execution_id,), queue=queue)
        else:
            execute_workflow_task.delay(execution_id)
        return

    if is_browser and not browser_dispatch_allowed():
        raise ExecutionRejected(
            'Browser automation cannot be dispatched inline in production.',
            code='browser_worker_required',
        )
    # Call the engine directly. This keeps local/test execution independent of
    # Celery task binding and never silently acknowledges queued work.
    run_execution(execution_id)


def write_execution_log(execution: AutomationExecution, level: str, message: str, payload: dict | None = None) -> None:
    ExecutionLog.objects.create(
        execution=execution,
        level=level,
        message=redact_text(message)[:8000],
        payload=redact_mapping(payload or {}),
    )


def _log(execution_id: int, level: str, message: str, payload: dict | None = None) -> None:
    try:
        execution = AutomationExecution.objects.get(pk=execution_id)
        write_execution_log(execution, level, message, payload)
    except Exception:
        # Logging must never turn a successful or retryable action into an
        # unhandled worker failure; fall back to the redacting application log.
        logger.warning('Could not persist execution log for execution %s', execution_id)


def parse_steps(source: WorkflowVersion | AutomationWorkflow) -> list[dict[str, Any]]:
    """Parse steps from an approved version, never from mutable workflow config."""
    if isinstance(source, WorkflowVersion):
        version = source
    else:
        try:
            version = resolve_approved_version(source)
        except ExecutionRejected as exc:
            raise ExecutionConfigurationError(str(exc), code=exc.code) from exc
    config = version.config or {}
    if not isinstance(config, dict):
        raise ExecutionConfigurationError('Workflow version config must be an object.')
    raw_steps = config.get('steps')
    if raw_steps is None and 'action' in config:
        raw_steps = [config['action']]
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ExecutionConfigurationError('Workflow must define at least one execution step.')

    max_steps = int(getattr(settings, 'AUTOMATION_MAX_STEPS', DEFAULT_MAX_STEPS))
    if len(raw_steps) > max_steps:
        raise ExecutionConfigurationError('Workflow has too many steps.')

    steps: list[dict[str, Any]] = []
    for index, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, dict):
            raise ExecutionConfigurationError('Each workflow step must be an object.')
        unknown = set(raw_step) - {'type', 'config', 'name'}
        if unknown:
            raise ExecutionConfigurationError('Workflow step contains unsupported keys.')
        action_type = raw_step.get('type')
        action_config = raw_step.get('config', {})
        if not isinstance(action_config, dict):
            raise ExecutionConfigurationError('Workflow step config must be an object.')
        get_action(action_type)
        steps.append({'type': action_type, 'config': action_config, 'index': index})
    return steps


def _version_error(execution: AutomationExecution) -> str | None:
    version = execution.workflow_version
    if version is None:
        return 'Execution has no approved workflow version.'
    if version.workflow_id != execution.workflow_id:
        return 'Execution version does not belong to the workflow.'
    if not version.approved:
        return 'Execution version is not approved.'
    return None


def _tenant_error(execution: AutomationExecution) -> str | None:
    workflow = execution.workflow
    if execution.subscription_id and execution.subscription:
        if execution.subscription.customer_id != workflow.customer_id:
            return 'Execution subscription does not belong to the workflow customer.'
    if workflow.request_id and workflow.request:
        if workflow.request.customer_id != workflow.customer_id:
            return 'Workflow request does not belong to the workflow customer.'
    if execution.client_id and execution.client_id != workflow.customer_id:
        return 'Execution client does not belong to the workflow customer.'
    work_item = execution.work_item
    if work_item is not None:
        if not work_item.automation_eligible:
            return 'Work item is not automation eligible.'
        if work_item.client_id and work_item.client_id != workflow.customer_id:
            return 'Work item belongs to a different client.'
        if work_item.automation_workflow_id and work_item.automation_workflow_id != workflow.pk:
            return 'Work item is linked to a different workflow.'
    if execution.execution_context == AutomationExecution.CONTEXT_INTERNAL:
        if not is_global_manager(execution.requested_by):
            return 'Internal execution has no authorized requesting staff user.'
        if not is_global_manager(execution.operator):
            return 'Internal execution has no authorized staff operator.'
    return None


def _failure_entry(
    event: str,
    code: str,
    message: str,
    *,
    attempt: int | None = None,
    **extra,
) -> dict:
    """Build a compact, redacted failure-history entry."""
    entry = {
        'at': timezone.now().isoformat(),
        'event': str(event)[:40],
        'code': str(code or '')[:64],
        'message': redact_text(message)[:1000],
    }
    if attempt is not None:
        entry['attempt'] = int(attempt)
    for key, value in extra.items():
        if value is not None:
            entry[key] = str(value)[:200]
    return entry


def _append_failure(execution, entry: dict) -> None:
    history = execution.failure_history if isinstance(execution.failure_history, list) else []
    history.append(entry)
    # Bounded append-only history; ExecutionLog remains the detailed audit trail.
    execution.failure_history = history[-20:]


def _mark_unresolved_for_review(execution_id: int, *, code: str, reason: str) -> list[int]:
    """Escalate running/unknown actions without ever replaying them."""
    escalated: list[int] = []
    for record in unresolved_actions(execution_id):
        classification = 'worker_lost' if record.state == 'running' else 'post_send_unknown'
        if escalate_to_review(
            record,
            code=code,
            classification=classification,
            reason=reason,
        ):
            escalated.append(record.pk)
    return escalated


def _action_retry_allowed(action_record, exc: ActionError, metadata: dict) -> bool:
    """Only retry an action when its own policy and failure phase allow it."""
    classification = (
        getattr(exc, 'failure_classification', None)
        or metadata.get('failure_phase')
        or (action_record.result_metadata or {}).get('failure_phase')
    )
    if classification in {'post_send_unknown', 'worker_lost'}:
        return False
    safety = (
        metadata.get('retry_safety')
        or (action_record.result_metadata or {}).get('retry_safety')
    )
    return safety in {'safe', 'provider_idempotency'}


def _finish(
    execution_id: int,
    status: str,
    *,
    code: str = '',
    message: str = '',
    result: dict | None = None,
    completed_at=None,
    worker_token: str | None = None,
    attempt: int | None = None,
) -> None:
    """Write a terminal state, refusing writes from a superseded worker.

    ``worker_token`` is optional for preflight failures that happen before a
    worker ever claimed the row. When supplied, the UPDATE is guarded so a
    stale worker cannot overwrite a newer attempt's terminal state.
    """
    now = completed_at or timezone.now()
    with transaction.atomic():
        queryset = AutomationExecution.objects.filter(pk=execution_id)
        if worker_token is not None:
            # An empty token is meaningful: it means "the row had not been
            # claimed when preflight read it", so a later claim must invalidate
            # this write.
            queryset = queryset.filter(worker_token=worker_token)
        execution = queryset.first()
        if execution is None:
            logger.warning('Terminal write skipped for %s (ownership lost).', execution_id)
            return
        if execution.is_terminal and status != execution.status:
            logger.warning(
                'Terminal write skipped for %s (already %s).', execution_id, execution.status,
            )
            return
        started = execution.started_at
        execution.status = status
        execution.completed_at = now
        execution.duration_seconds = max(0.0, (now - started).total_seconds()) if started else 0.0
        execution.failure_code = code[:64]
        execution.error_message = redact_text(message)[:8000]
        execution.next_retry_at = None
        execution.worker_token = '' if status == 'succeeded' else execution.worker_token
        if result is not None:
            execution.result = redact_mapping(result)
        if status in {'failed', 'timed_out'}:
            _append_failure(
                execution,
                _failure_entry(
                    'terminal_failure', code, message,
                    attempt=attempt, previous_status='running',
                ),
            )
        execution.save(update_fields=[
            'status', 'completed_at', 'duration_seconds', 'failure_code',
            'error_message', 'next_retry_at', 'result', 'worker_token',
            'failure_history',
        ])


def _finish_retry_exhausted(
    execution_id: int,
    *,
    result: dict | None,
    owned_token: str | None,
    max_attempts: int,
) -> bool:
    """Finalize an exhausted execution without using a stale in-memory row.

    The pre-claim ``execution`` object still holds the token observed before
    ``_claim_execution()`` rotated it. This helper reads the current row and
    only uses a token that is either provably still owned by this worker or
    has already been conditionally revoked as abandoned. A live token owned by
    somebody else is never used, so no ownership guard is bypassed.
    """
    with transaction.atomic():
        current = AutomationExecution.objects.filter(pk=execution_id).first()
        if current is None or current.is_terminal:
            return False

        token = str(current.worker_token or '')
        if token and token == owned_token:
            # Our last successful claim is still the current lease.
            pass
        elif token:
            # Another worker owns the row. Only a stale, exhausted lease may be
            # revoked, and the revocation must match every observed field.
            if current.attempt_count < max_attempts or _execution_is_live(current):
                return False
            invalidated = AutomationExecution.objects.filter(
                pk=execution_id,
                status=current.status,
                worker_token=token,
                attempt_count=current.attempt_count,
            ).update(worker_token='')
            if not invalidated:
                return False
            token = ''
        elif current.attempt_count < max_attempts:
            # An unowned row below the attempt cap is not actually exhausted.
            return False

        _finish(
            execution_id, 'failed',
            code='retry_exhausted',
            message='Execution retry limit reached.',
            result=result,
            worker_token=token,
        )
    return True


def _fail(
    execution_id: int,
    code: str,
    message: str,
    *,
    worker_token: str | None = None,
    result: dict | None = None,
) -> None:
    """Preflight failure, guarded by the token observed before any claim."""
    _log(execution_id, 'error', message, {'failure_code': code})
    _finish(
        execution_id, 'failed', code=code, message=message,
        result=result, worker_token=worker_token,
    )


def _finalize_active_action(
    active_action: ActionExecution | None,
    worker_token: str,
    *,
    code: str,
    classification: str,
    failure_phase: str | None = None,
    metadata: dict[str, Any] | None = None,
    action_states: dict[int, ActionExecution] | None = None,
) -> ActionExecution | None:
    """Release the active action lease only while this worker still owns it.

    ``fail_action`` is a single conditional UPDATE on ``state='running'`` and the
    exact owner token. A row that was already finalized, taken over, or moved to
    an ambiguous review state by another worker is therefore never overwritten.
    The refreshed record is returned only when this worker's write landed.
    ``action_states`` is updated so a later attempt never reuses a stale
    in-memory copy.
    """
    if active_action is None:
        return None
    merged_metadata = dict(active_action.result_metadata or {})
    merged_metadata.update(metadata or {})
    merged_metadata['failure_phase'] = failure_phase or classification
    merged_metadata['action_type'] = active_action.action_type
    updated = fail_action(
        active_action,
        worker_token,
        code=code,
        classification=classification,
        metadata=merged_metadata,
    )
    if updated is not None and action_states is not None:
        action_states[updated.action_index] = updated
    return updated


def _execution_timeout_seconds() -> float:
    try:
        return max(1.0, float(getattr(settings, 'AUTOMATION_EXECUTION_TIMEOUT_SECONDS', DEFAULT_EXECUTION_TIMEOUT)))
    except (TypeError, ValueError):
        return float(DEFAULT_EXECUTION_TIMEOUT)


def _max_attempts() -> int:
    try:
        return max(1, int(getattr(settings, 'AUTOMATION_MAX_EXECUTION_ATTEMPTS', DEFAULT_MAX_ATTEMPTS)))
    except (TypeError, ValueError):
        return DEFAULT_MAX_ATTEMPTS


def _retry_backoff_seconds() -> float:
    try:
        return max(0.0, float(getattr(settings, 'AUTOMATION_RETRY_BACKOFF_SECONDS', DEFAULT_RETRY_BACKOFF)))
    except (TypeError, ValueError):
        return DEFAULT_RETRY_BACKOFF


def _stale_execution_seconds() -> float:
    """How long a ``running`` row may stay untouched before another worker may take it over.

    A row younger than this belongs to a live worker; executing it again would
    replay side effects. Keep the window comfortably larger than the execution
    timeout so an in-flight retry is never stolen.
    """
    try:
        return max(
            1.0,
            float(getattr(settings, 'AUTOMATION_STALE_EXECUTION_SECONDS', DEFAULT_STALE_EXECUTION_SECONDS)),
        )
    except (TypeError, ValueError):
        return float(DEFAULT_STALE_EXECUTION_SECONDS)


def _stale_anchor(execution: AutomationExecution):
    """Timestamp used for staleness; legacy rows fall back to ``started_at``."""
    return execution.last_heartbeat_at or execution.started_at


def _execution_is_live(execution: AutomationExecution, *, now=None) -> bool:
    now = now or timezone.now()
    anchor = _stale_anchor(execution)
    return bool(
        anchor
        and (now - anchor).total_seconds() <= _stale_execution_seconds()
    )


def _claim_execution(execution_id: int, max_attempts: int) -> tuple[str | None, str | None]:
    """Atomically claim one execution and return ``(token, blocker)``.

    The claim is a single conditional UPDATE rather than a lock + read + save.
    That matters on SQLite, where ``select_for_update()`` is a no-op: a single
    ``UPDATE ... WHERE`` is the only portable way to make two workers race
    safely. A worker that loses the race gets ``blocker='running'`` and must not
    perform any side effect.
    """
    now = timezone.now()
    stale_cutoff = now - timedelta(seconds=_stale_execution_seconds())
    token = uuid.uuid4().hex

    claimable = (
        Q(status='queued', next_retry_at__isnull=True)
        | Q(status='queued', next_retry_at__lte=now)
        | Q(status='running', last_heartbeat_at__lt=stale_cutoff)
        | Q(status='running', last_heartbeat_at__isnull=True, started_at__lt=stale_cutoff)
    )
    updated = (
        AutomationExecution.objects
        .filter(Q(pk=execution_id) & claimable & Q(attempt_count__lt=max_attempts))
        .update(
            status='running',
            worker_token=token,
            attempt_count=F('attempt_count') + 1,
            started_at=Coalesce('started_at', Value(now)),
            last_heartbeat_at=now,
            next_retry_at=None,
            dispatch_failed=False,
        )
    )
    if updated:
        return token, None

    current = AutomationExecution.objects.filter(pk=execution_id).first()
    if current is None:
        return None, 'missing'
    if current.status in TERMINAL_STATUSES:
        return None, current.status
    if current.attempt_count >= max_attempts:
        return None, 'retry_exhausted'
    return None, 'running'


def _owns_execution(execution_id: int, token: str) -> bool:
    """True while this worker still owns the execution (including retry sleep)."""
    return (
        AutomationExecution.objects
        .filter(pk=execution_id, worker_token=token)
        .exclude(status__in=TERMINAL_STATUSES)
        .exists()
    )


def _heartbeat(execution_id: int, token: str) -> bool:
    """Refresh liveness; False means ownership was lost before a side effect."""
    return bool(
        AutomationExecution.objects
        .filter(pk=execution_id, worker_token=token, status='running')
        .update(last_heartbeat_at=timezone.now())
    )


def _owned_update(execution_id: int, token: str, **values) -> bool:
    """Conditional state write that can never affect a superseded attempt."""
    return bool(
        AutomationExecution.objects
        .filter(pk=execution_id, worker_token=token)
        .exclude(status__in=TERMINAL_STATUSES)
        .update(**values)
    )


def run_execution(execution_id: int) -> dict[str, Any]:
    """Execute a queued execution. Safe to call repeatedly (idempotent)."""
    execution = (
        AutomationExecution.objects.select_related(
            'workflow',
            'workflow__request',
            'subscription',
            'client',
            'workflow_version',
            'requested_by',
            'operator',
            'work_item',
        )
        .filter(pk=execution_id)
        .first()
    )
    if execution is None:
        logger.warning('Execution %s does not exist', execution_id)
        return {'status': 'missing', 'execution_id': execution_id}
    if execution.status == 'succeeded':
        return {'status': 'succeeded', 'execution_id': execution_id, 'duplicate': True}
    if execution.status in {'cancelled', 'timed_out'}:
        return {'status': execution.status, 'execution_id': execution_id, 'duplicate': True}
    # A second delivery arriving while a worker owns this row must not even run
    # preflight checks; those can write a terminal status for a live execution.
    if execution.status == 'running' and _execution_is_live(execution):
        return {'status': 'running', 'execution_id': execution_id, 'duplicate': True}

    tenant_error = _tenant_error(execution)
    if tenant_error:
        _fail(execution_id, 'tenant_mismatch', tenant_error, worker_token=execution.worker_token)
        return {'status': 'failed', 'execution_id': execution_id, 'failure_code': 'tenant_mismatch'}

    version_error = _version_error(execution)
    if version_error:
        _fail(execution_id, 'approved_version_required', version_error, worker_token=execution.worker_token)
        return {'status': 'failed', 'execution_id': execution_id, 'failure_code': 'approved_version_required'}

    workflow = execution.workflow
    if workflow.status != 'active':
        _fail(execution_id, 'workflow_not_active', 'Workflow is no longer active.', worker_token=execution.worker_token)
        return {'status': 'failed', 'execution_id': execution_id, 'failure_code': 'workflow_not_active'}

    billable = requires_billing(execution)
    customer = execution.client or workflow.customer
    subscription = execution.subscription or (active_subscription_for(customer) if billable else None)
    if billable:
        if not subscription or subscription.customer_id != customer.pk or not subscription.is_currently_active:
            _fail(
                execution_id, 'subscription_inactive',
                'An active subscription is required to execute workflows.',
                worker_token=execution.worker_token,
            )
            return {'status': 'failed', 'execution_id': execution_id, 'failure_code': 'subscription_inactive'}

    try:
        steps = parse_steps(execution.workflow_version)
    except ExecutionConfigurationError as exc:
        _fail(execution_id, exc.code, str(exc), worker_token=execution.worker_token)
        return {'status': 'failed', 'execution_id': execution_id, 'failure_code': exc.code}

    timeout_seconds = _execution_timeout_seconds()
    deadline = time.monotonic() + timeout_seconds
    max_attempts = _max_attempts()
    backoff = _retry_backoff_seconds()

    result = dict(execution.result or {})
    completed_steps = {int(index) for index in (result.get('completed_steps') or []) if str(index).isdigit()}
    step_results = list(result.get('steps') or [])
    action_states = ensure_action_states(
        execution,
        steps,
        completed_steps=completed_steps,
        step_results=step_results,
    )
    # A succeeded action row is authoritative even if the execution-level
    # checkpoint write was lost in a crash.
    completed_steps |= {
        index for index, record in action_states.items()
        if record.state == 'succeeded'
    }
    known_step_results = {
        int(item.get('step')) for item in step_results
        if isinstance(item, dict) and str(item.get('step', '')).isdigit()
    }
    for index, record in action_states.items():
        if record.state == 'succeeded' and index not in known_step_results:
            step_results.append({
                'step': index,
                'type': record.action_type,
                'status': 'succeeded',
                'detail': redact_mapping(record.result_metadata or {}),
            })
    result = {'completed_steps': sorted(completed_steps), 'steps': step_results}

    # A stale duplicate delivery must not take over an action whose external
    # outcome was never resolved. Recovery/operator review owns those rows.
    unresolved = _mark_unresolved_for_review(
        execution_id,
        code='action_outcome_unknown',
        reason='An unresolved external action was found before execution resumed.',
    )
    if unresolved:
        _finish(
            execution_id, 'failed',
            code='action_outcome_unknown',
            message='An external action has an unknown outcome and needs manual review.',
            result=result,
            worker_token=execution.worker_token,
        )
        _log(
            execution_id, 'error',
            'Execution stopped because an action outcome is unknown.',
            {'event': 'action_outcome_unknown', 'actions': unresolved},
        )
        return {'status': 'failed', 'execution_id': execution_id, 'failure_code': 'action_outcome_unknown'}

    owned_token: str | None = None
    for attempt in range(max_attempts):
        if attempt and billable and subscription:
            subscription.refresh_from_db(fields=['status', 'is_active', 'billing_period_end'])
            if not subscription.is_currently_active:
                _fail(
                    execution_id, 'subscription_inactive',
                    'Subscription is no longer active.',
                    worker_token=owned_token,
                )
                return {'status': 'failed', 'execution_id': execution_id, 'failure_code': 'subscription_inactive'}

        token, blocker = _claim_execution(execution_id, max_attempts)
        if blocker == 'retry_exhausted':
            _finish_retry_exhausted(
                execution_id,
                result=result,
                owned_token=owned_token,
                max_attempts=max_attempts,
            )
            _log(execution_id, 'error', 'Execution retry limit reached.', {'failure_code': 'retry_exhausted'})
            return {'status': 'failed', 'execution_id': execution_id, 'failure_code': 'retry_exhausted'}
        if blocker:
            if blocker == 'missing':
                return {'status': 'missing', 'execution_id': execution_id}
            return {'status': blocker, 'execution_id': execution_id, 'duplicate': True}
        owned_token = token

        current = AutomationExecution.objects.select_related('workflow', 'subscription').get(pk=execution_id)
        if execution.status == 'running':
            # A fresh claim succeeded on a row another worker had abandoned.
            _log(execution_id, 'warning', 'Taking over a stale running execution.', {'event': 'stale_takeover'})
        elif current.attempt_count > 1:
            _log(execution_id, 'info', 'Resuming after a scheduled in-task retry.', {
                'event': 'scheduled_retry', 'attempt': current.attempt_count,
            })

        _log(execution_id, 'info', f'Execution attempt {attempt + 1}/{max_attempts} started.', {'attempt': attempt + 1})

        context = ActionContext(
            execution=current,
            workflow=workflow,
            customer=customer,
            deadline=deadline,
        )
        active_action = None

        try:
            for step in steps:
                index = step['index']
                if index in completed_steps:
                    continue
                action_record = action_states[index]
                action_record.refresh_from_db()
                if action_record.state in REVIEW_STATES:
                    _finish(
                        execution_id, 'failed',
                        code='action_outcome_unknown',
                        message='An external action has an unknown outcome and needs manual review.',
                        result=result, worker_token=token, attempt=attempt + 1,
                    )
                    return {
                        'status': 'failed', 'execution_id': execution_id,
                        'failure_code': 'action_outcome_unknown',
                    }
                # Refresh liveness and verify ownership immediately before any
                # external side effect. A superseded worker stops here.
                if not _heartbeat(execution_id, token) or not _owns_execution(execution_id, token):
                    _log(execution_id, 'warning', 'Ownership lost before step execution.', {'step': index})
                    return {'status': 'duplicate', 'execution_id': execution_id, 'duplicate': True}
                if time.monotonic() > deadline:
                    raise ExecutionTimeout('Execution exceeded its time limit.')

                handler = get_action(step['type'])
                _owned_update(execution_id, token, current_step=index)

                _log(
                    execution_id,
                    'info',
                    f'Starting step {index + 1}/{len(steps)} ({step["type"]}).',
                    {
                        'step': index,
                        'type': step['type'],
                        'config': redact_mapping(
                            safe_action_config_for_log(step['type'], step['config'])
                        ),
                    },
                )
                # Second ownership check closes the gap between the heartbeat
                # and the durable action lease.
                if not _owns_execution(execution_id, token):
                    _log(execution_id, 'warning', 'Ownership lost before step side effect.', {'step': index})
                    return {'status': 'duplicate', 'execution_id': execution_id, 'duplicate': True}

                action_metadata = {
                    'action_type': step['type'],
                    'http_method': str(step['config'].get('method', '')).upper() or None,
                }
                action_record, blocker = begin_action(
                    action_record, token, metadata=action_metadata,
                )
                action_states[index] = action_record
                active_action = action_record
                if blocker == 'review':
                    _finish(
                        execution_id, 'failed',
                        code='action_outcome_unknown',
                        message='An external action has an unknown outcome and needs manual review.',
                        result=result, worker_token=token, attempt=attempt + 1,
                    )
                    return {
                        'status': 'failed', 'execution_id': execution_id,
                        'failure_code': 'action_outcome_unknown',
                    }
                if blocker:
                    _log(execution_id, 'warning', 'Action lease was not acquired.', {
                        'step': index, 'blocker': blocker,
                    })
                    return {'status': 'duplicate', 'execution_id': execution_id, 'duplicate': True}

                step_context = ActionContext(
                    execution=current,
                    workflow=workflow,
                    customer=customer,
                    deadline=deadline,
                    runtime=context.runtime,
                    action_idempotency_key=action_record.idempotency_key,
                    action_state_id=action_record.pk,
                )
                detail = handler.execute(step['config'], step_context) or {}
                clean_detail = redact_mapping(detail)
                # Persist the action outcome *before* the execution checkpoint.
                # If the worker dies after this write, recovery sees succeeded
                # and never replays the side effect.
                if not complete_action(action_record, token, clean_detail):
                    _log(execution_id, 'warning', 'Ownership lost after action side effect.', {'step': index})
                    return {'status': 'duplicate', 'execution_id': execution_id, 'duplicate': True}
                active_action = None
                completed_steps.add(index)
                step_results.append({
                    'step': index,
                    'type': step['type'],
                    'status': 'succeeded',
                    'detail': clean_detail,
                })
                result = {'completed_steps': sorted(completed_steps), 'steps': step_results}
                result_patch = getattr(context, 'runtime', {}).get('result_patch')
                if result_patch:
                    result.update(redact_mapping(result_patch))
                if not _owned_update(execution_id, token, result=redact_mapping(result)):
                    _log(execution_id, 'warning', 'Ownership lost before step checkpoint.', {'step': index})
                    return {'status': 'duplicate', 'execution_id': execution_id, 'duplicate': True}
                _log(execution_id, 'info', f'Step {index + 1} completed.', {'step': index, 'type': step['type']})

                # A handler that overran the deadline is still checkpointed so
                # its side effect is never replayed, but the run must not claim
                # success outside its budget.
                if time.monotonic() > deadline:
                    raise ExecutionTimeout('Execution exceeded its time limit after a step completed.')

            _finish(execution_id, 'succeeded', result=result, worker_token=token)
            _log(execution_id, 'info', 'Execution succeeded.', {'steps_completed': len(completed_steps)})
            return {'status': 'succeeded', 'execution_id': execution_id, 'attempts': attempt + 1}

        except ExecutionTimeout as exc:
            _finalize_active_action(
                active_action,
                token,
                code=exc.code,
                classification='post_send_unknown',
                failure_phase='post_send_unknown',
                action_states=action_states,
            )
            active_action = None
            _log(execution_id, 'error', str(exc), {'failure_code': exc.code})
            _finish(
                execution_id, 'timed_out', code=exc.code, message=str(exc),
                result=result, worker_token=token, attempt=attempt + 1,
            )
            return {'status': 'timed_out', 'execution_id': execution_id, 'failure_code': exc.code}

        except ActionError as exc:
            exc_metadata = dict(getattr(exc, 'metadata', {}) or {})
            explicit_classification = (
                getattr(exc, 'failure_classification', None)
                or exc_metadata.get('failure_phase')
            )
            if explicit_classification:
                classification = explicit_classification
            elif bool(getattr(exc, 'retryable', False)):
                # A legacy retryable handler may call an external system but
                # cannot prove where it stopped; do not auto-replay it.
                classification = 'post_send_unknown'
            else:
                classification = 'pre_send'
            failure_metadata = {
                **exc_metadata,
                'failure_phase': classification,
                'action_type': active_action.action_type if active_action else None,
            }
            updated_action = _finalize_active_action(
                active_action,
                token,
                code=exc.code,
                classification=classification,
                failure_phase=classification,
                metadata=failure_metadata,
                action_states=action_states,
            )
            active_action = None

            ambiguous = bool(
                updated_action and updated_action.state in REVIEW_STATES
            )
            retryable = (
                bool(getattr(exc, 'retryable', False))
                and not ambiguous
                and updated_action is not None
                and _action_retry_allowed(updated_action, exc, exc_metadata)
                and attempt + 1 < max_attempts
                and time.monotonic() < deadline
            )
            failure_code = exc.code
            if ambiguous and exc.code not in {
                'action_outcome_unknown',
                'email_delivery_outcome_unknown',
                'http_outcome_unknown',
            }:
                failure_code = 'action_outcome_unknown'
            _log(
                execution_id,
                'warning' if retryable else 'error',
                f'Action failed: {exc}',
                {
                    'failure_code': failure_code,
                    'retryable': retryable,
                    'attempt': attempt + 1,
                    'action_state': updated_action.state if updated_action else 'unknown',
                },
            )
            if retryable:
                retry_at = timezone.now() + timedelta(seconds=backoff)
                with transaction.atomic():
                    retry_row = AutomationExecution.objects.filter(
                        pk=execution_id, worker_token=token,
                    ).first()
                    if retry_row is None:
                        return {'status': 'duplicate', 'execution_id': execution_id, 'duplicate': True}
                    retry_row.status = 'queued'
                    retry_row.next_retry_at = retry_at
                    retry_row.error_message = redact_text(str(exc))[:8000]
                    retry_row.failure_code = failure_code[:64]
                    retry_row.result = redact_mapping(result)
                    _append_failure(
                        retry_row,
                        _failure_entry(
                            'scheduled_retry', failure_code, str(exc),
                            attempt=attempt + 1, next_retry_at=retry_at.isoformat(),
                        ),
                    )
                    retry_row.save(update_fields=[
                        'status', 'next_retry_at', 'error_message',
                        'failure_code', 'result', 'failure_history',
                    ])
                _log(execution_id, 'warning', 'Execution scheduled for retry.', {'retry_at': retry_at.isoformat()})
                if backoff:
                    time.sleep(backoff)
                continue
            _finish(
                execution_id, 'failed', code=failure_code, message=str(exc),
                result=result, worker_token=token, attempt=attempt + 1,
            )
            return {'status': 'failed', 'execution_id': execution_id, 'failure_code': failure_code}

        except ExecutionConfigurationError as exc:
            _finalize_active_action(
                active_action,
                token,
                code=exc.code,
                classification='configuration',
                failure_phase='configuration',
                action_states=action_states,
            )
            active_action = None
            _finish(
                execution_id, 'failed', code=exc.code, message=str(exc),
                result=result, worker_token=token, attempt=attempt + 1,
            )
            _log(execution_id, 'error', f'Execution configuration error: {exc}', {'failure_code': exc.code})
            return {'status': 'failed', 'execution_id': execution_id, 'failure_code': exc.code}

        except AutomationExecutionError as exc:
            _finalize_active_action(
                active_action,
                token,
                code=exc.code,
                classification='post_send_unknown',
                failure_phase='post_send_unknown',
                action_states=action_states,
            )
            active_action = None
            _finish(
                execution_id, 'failed', code=exc.code, message=str(exc),
                result=result, worker_token=token, attempt=attempt + 1,
            )
            _log(execution_id, 'error', f'Execution failed: {exc}', {'failure_code': exc.code})
            return {'status': 'failed', 'execution_id': execution_id, 'failure_code': exc.code}

        except Exception as exc:
            # Never persist a raw exception message: it can contain request/credential data.
            _finalize_active_action(
                active_action,
                token,
                code='unexpected_error',
                classification='post_send_unknown',
                failure_phase='post_send_unknown',
                action_states=action_states,
            )
            active_action = None
            logger.error('Unexpected execution failure for %s (%s)', execution_id, exc.__class__.__name__)
            _finish(
                execution_id,
                'failed',
                code='unexpected_error',
                message='Unexpected execution error.',
                result=result,
                worker_token=token,
                attempt=attempt + 1,
            )
            _log(execution_id, 'error', 'Unexpected execution error.', {'failure_code': 'unexpected_error'})
            return {'status': 'failed', 'execution_id': execution_id, 'failure_code': 'unexpected_error'}

        finally:
            # Safety net: an exception path must never leave a lease that this
            # worker still owns in ``running``. The finalizer is ownership-safe;
            # a row finalized or taken over elsewhere is left untouched. Failure
            # here must not mask the original exception.
            try:
                if active_action is not None:
                    _finalize_active_action(
                        active_action,
                        token,
                        code='action_outcome_unknown',
                        classification='post_send_unknown',
                        failure_phase='post_send_unknown',
                        action_states=action_states,
                    )
            except Exception:
                logger.exception(
                    'Could not finalize the active action for execution %s', execution_id,
                )
            # Always close browser contexts/processes, including timeout,
            # cancellation, required-step failure and unexpected exceptions.
            cleanup_action_runtime(context)

    _finish(
        execution_id, 'failed', code='retry_exhausted',
        message='Execution retry limit reached.', result=result,
        worker_token=token,
    )
    _log(execution_id, 'error', 'Execution retry limit reached.', {'failure_code': 'retry_exhausted'})
    return {'status': 'failed', 'execution_id': execution_id, 'failure_code': 'retry_exhausted'}
