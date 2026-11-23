"""Shared read-side helpers for the staff-only internal RPA operations console.

This module is deliberately read-only. It is the single source of truth for:

* which records count as "internal RPA" (never customer automation);
* how execution filters and dashboard KPIs are calculated;
* how persisted results, logs and failure reasons are made safe to render.

Views in both ``automation`` and ``rpa_dashboard`` use these helpers so the
operations console cannot silently drift from the Phase 2/3 architecture.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from django.conf import settings
from django.db.models import Q, QuerySet
from django.utils import timezone

from .execution.action_state import REVIEW_STATES
from .execution.actions import workflow_uses_browser_actions
from .models import (
    ActionExecution,
    AutomationExecution,
    AutomationWorkflow,
    BrowserDomainAllowlist,
)
from .security.redaction import redact_mapping, redact_text


# Keys that may point at private storage or local paths. They are dropped, not
# merely redacted, because even a redacted path can reveal the storage layout.
_SENSITIVE_PATH_KEYS = frozenset({
    'storage_key',
    'storage_path',
    'artifact_key',
    'artifact_path',
    'file_path',
    'filepath',
    'filesystem_path',
    'absolute_path',
    'full_path',
    'local_path',
    'private_path',
    'traceback',
    'stack_trace',
    'stacktrace',
})

_MAX_RENDERED_LOG_CHARS = 2000
_MAX_RENDERED_FAILURE_CHARS = 1000


def internal_workflow_queryset() -> QuerySet[AutomationWorkflow]:
    """Internal RPA workflows only; customer-facing workflows are excluded."""
    return (
        AutomationWorkflow.objects
        .filter(managed_internally=True)
        .select_related('customer')
        .order_by('title', 'pk')
    )


def internal_execution_queryset() -> QuerySet[AutomationExecution]:
    """Real execution records for internal operations only.

    ``execution_context`` is enforced in the queryset, not after loading an
    object, so a customer execution can never appear in the console.
    """
    return (
        AutomationExecution.objects
        .filter(execution_context=AutomationExecution.CONTEXT_INTERNAL)
        .select_related(
            'workflow',
            'workflow_version',
            'client',
            'requested_by',
            'operator',
            'work_item',
        )
    )


def parse_iso_date(value: Any) -> date | None:
    """Parse a YYYY-MM-DD filter value; invalid or empty values return None."""
    if value in (None, ''):
        return None
    try:
        return date.fromisoformat(str(value).strip())
    except (TypeError, ValueError):
        return None


def apply_execution_filters(
    queryset: QuerySet[AutomationExecution],
    data: Any,
) -> tuple[QuerySet[AutomationExecution], dict[str, Any]]:
    """Apply staff-supplied GET filters to an internal execution queryset.

    Returns the filtered queryset plus a serialisable description of the active
    filters for the template. Invalid values are ignored rather than raising a
    500, but are reported so the operator can correct the URL/form.
    """
    active: dict[str, Any] = {
        'status': '',
        'workflow': '',
        'customer': '',
        'operator': '',
        'date_from': '',
        'date_to': '',
        'invalid_dates': False,
    }

    status = str(data.get('status') or '').strip()
    if status in dict(AutomationExecution.STATUS_CHOICES):
        queryset = queryset.filter(status=status)
        active['status'] = status

    for key, field in (
        ('workflow', 'workflow_id'),
        ('customer', 'client_id'),
        ('operator', 'operator_id'),
    ):
        raw = str(data.get(key) or '').strip()
        if raw.isdigit():
            queryset = queryset.filter(**{field: int(raw)})
            active[key] = raw

    raw_from = str(data.get('date_from') or '').strip()
    raw_to = str(data.get('date_to') or '').strip()
    date_from = parse_iso_date(raw_from)
    date_to = parse_iso_date(raw_to)
    if raw_from and date_from is None:
        active['invalid_dates'] = True
    if raw_to and date_to is None:
        active['invalid_dates'] = True
    if date_from:
        queryset = queryset.filter(created_at__date__gte=date_from)
        active['date_from'] = date_from.isoformat()
    if date_to:
        queryset = queryset.filter(created_at__date__lte=date_to)
        active['date_to'] = date_to.isoformat()

    return queryset, active


def filter_choices() -> dict[str, Any]:
    """Bounded option lists for filter controls (no secrets or config)."""
    return {
        'statuses': AutomationExecution.STATUS_CHOICES,
        'workflows': list(
            internal_workflow_queryset().values_list('pk', 'title')
        ),
        'customers': list(
            AutomationWorkflow.objects
            .filter(managed_internally=True)
            .select_related('customer')
            .order_by('customer__name')
            .values_list('customer_id', 'customer__name')
            .distinct()
        ),
        'operators': list(
            AutomationExecution.objects
            .filter(execution_context=AutomationExecution.CONTEXT_INTERNAL)
            .exclude(operator__isnull=True)
            .order_by('operator__username')
            .values_list('operator_id', 'operator__username')
            .distinct()
        ),
    }


def _stale_cutoff() -> Any:
    """Cutoff for a running row that has stopped reporting progress."""
    try:
        seconds = max(1.0, float(getattr(settings, 'AUTOMATION_STALE_EXECUTION_SECONDS', 900)))
    except (TypeError, ValueError):
        seconds = 900.0
    return timezone.now() - timedelta(seconds=seconds)


def stuck_execution_queryset(queryset: QuerySet[AutomationExecution]) -> QuerySet[AutomationExecution]:
    """Running executions whose worker heartbeat has gone quiet."""
    cutoff = _stale_cutoff()
    return queryset.filter(
        Q(status='running', last_heartbeat_at__lt=cutoff)
        | Q(status='running', last_heartbeat_at__isnull=True, started_at__lt=cutoff)
    ).order_by('last_heartbeat_at', 'started_at', 'pk')


def dispatch_failed_queryset(queryset: QuerySet[AutomationExecution]) -> QuerySet[AutomationExecution]:
    """Queued executions whose broker publish failed after commit."""
    return queryset.filter(status='queued', dispatch_failed=True).order_by('created_at', 'pk')


def due_retry_queryset(queryset: QuerySet[AutomationExecution]) -> QuerySet[AutomationExecution]:
    """Queued executions whose scheduled retry is due for dispatch recovery."""
    return queryset.filter(
        status='queued', next_retry_at__isnull=False, next_retry_at__lte=timezone.now()
    ).order_by('next_retry_at', 'pk')


def needs_review_queryset(queryset: QuerySet[AutomationExecution]) -> QuerySet[AutomationExecution]:
    """Executions with an unresolved or ambiguous external action."""
    return (
        queryset
        .filter(action_states__state__in=REVIEW_STATES)
        .distinct()
        .order_by('-created_at')
    )


def recent_needs_review(queryset: QuerySet[AutomationExecution], limit: int = 10):
    return list(needs_review_queryset(queryset)[:limit])


def recent_stuck(queryset: QuerySet[AutomationExecution], limit: int = 10):
    return list(stuck_execution_queryset(queryset)[:limit])


def compute_dashboard_metrics(queryset: QuerySet[AutomationExecution]) -> dict[str, Any]:
    """Calculate KPIs from real ``AutomationExecution`` rows.

    Definitions (all scoped to internal executions and the active date filter):

    * ``total_executions`` - every matching row.
    * ``running_executions`` - ``status='running'``.
    * ``successful_executions`` - ``status='succeeded'``.
    * ``failed_executions`` - ``status='failed'`` (``timed_out`` is tracked
      separately and included in "failures requiring attention").
    * ``timed_out_executions`` - ``status='timed_out'``.
    * ``pending_executions`` - ``status='queued'`` (queued/retry-waiting).
    * ``success_rate`` - succeeded / (succeeded + failed + timed_out) * 100,
      rounded to one decimal. Cancelled, queued and running rows are excluded
      from the denominator; an empty denominator yields 0.0.
    """
    total = queryset.count()
    succeeded = queryset.filter(status='succeeded').count()
    failed = queryset.filter(status='failed').count()
    timed_out = queryset.filter(status='timed_out').count()
    decided = succeeded + failed + timed_out
    stuck = stuck_execution_queryset(queryset).count()
    dispatch_failed = dispatch_failed_queryset(queryset).count()
    due_retry = due_retry_queryset(queryset).count()
    needs_review = needs_review_queryset(queryset).count()
    return {
        'total_executions': total,
        'running_executions': queryset.filter(status='running').count(),
        'successful_executions': succeeded,
        'failed_executions': failed,
        'timed_out_executions': timed_out,
        'pending_executions': queryset.filter(status='queued').count(),
        'cancelled_executions': queryset.filter(status='cancelled').count(),
        'stuck_executions': stuck,
        'dispatch_failed_executions': dispatch_failed,
        'due_retry_executions': due_retry,
        'needs_review_executions': needs_review,
        'attention_executions': failed + timed_out + stuck + dispatch_failed + due_retry + needs_review,
        'success_rate': round((succeeded / decided) * 100, 1) if decided else 0.0,
    }


def recent_activity(queryset: QuerySet[AutomationExecution], limit: int = 10):
    return list(queryset.order_by('-created_at')[:limit])


def recent_failures(queryset: QuerySet[AutomationExecution], limit: int = 10):
    """Failed/timed-out runs that still need an operator decision."""
    return list(
        queryset
        .filter(status__in=['failed', 'timed_out'])
        .order_by('-created_at')[:limit]
    )


def _strip_sensitive_paths(value: Any, *, depth: int = 0) -> Any:
    if depth > 12:
        return '***OMITTED***'
    if isinstance(value, dict):
        return {
            key: _strip_sensitive_paths(item, depth=depth + 1)
            for key, item in value.items()
            if str(key).lower() not in _SENSITIVE_PATH_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [_strip_sensitive_paths(item, depth=depth + 1) for item in value]
    return value


def safe_result(execution: AutomationExecution) -> dict[str, Any]:
    """Structured result with secrets redacted and path-like keys removed."""
    result = execution.result if isinstance(execution.result, dict) else {}
    cleaned = _strip_sensitive_paths(result)
    redacted = redact_mapping(cleaned)
    return redacted if isinstance(redacted, dict) else {}


def step_history(execution: AutomationExecution) -> list[dict[str, Any]]:
    """Per-action history derived from the engine's checkpointed result."""
    result = safe_result(execution)
    steps = result.get('steps')
    if not isinstance(steps, list):
        return []
    return [step for step in steps if isinstance(step, dict)]


def action_state_history(execution: AutomationExecution) -> list[dict[str, Any]]:
    """Durable action states with redacted metadata for staff display."""
    records = ActionExecution.objects.filter(execution=execution).order_by('action_index')
    output: list[dict[str, Any]] = []
    for record in records:
        metadata = _strip_sensitive_paths(
            record.result_metadata if isinstance(record.result_metadata, dict) else {}
        )
        output.append({
            'action_index': record.action_index,
            'action_type': record.action_type,
            'state': record.state,
            'attempt': record.attempt,
            'failure_classification': record.failure_classification,
            'failure_code': record.failure_code,
            'started_at': record.started_at,
            'completed_at': record.completed_at,
            'idempotency_prefix': str(record.idempotency_key)[:12],
            'metadata': redact_mapping(metadata),
        })
    return output


def safe_logs(execution: AutomationExecution, limit: int = 200) -> list[dict[str, Any]]:
    """Logs already redacted at write time, redacted again for defence in depth."""
    output: list[dict[str, Any]] = []
    for log in execution.logs.order_by('created_at')[:limit]:
        payload = _strip_sensitive_paths(log.payload if isinstance(log.payload, dict) else {})
        output.append({
            'level': log.level,
            'created_at': log.created_at,
            'message': redact_text(log.message)[:_MAX_RENDERED_LOG_CHARS],
            'payload': redact_mapping(payload),
        })
    return output


def safe_failure_reason(execution: AutomationExecution) -> str:
    return redact_text(execution.error_message or '').strip()[:_MAX_RENDERED_FAILURE_CHARS]


def visible_artifacts(execution: AutomationExecution):
    """Artifacts belonging to this execution's tenant, with safe references only.

    ``storage_key`` is never selected into a template context; callers render
    ``artifact.public_reference`` instead.
    """
    customer_id = execution.client_id or execution.workflow.customer_id
    queryset = execution.artifacts.select_related('customer').order_by('-created_at')
    if customer_id:
        queryset = queryset.filter(customer_id=customer_id)
    return list(queryset.only(
        'pk', 'kind', 'display_name', 'content_type', 'byte_size',
        'created_at', 'customer_id', 'execution_id',
    ))


def browser_allowlist_for(customer) -> list[dict[str, Any]]:
    """Active browser destinations for a workflow's customer."""
    if customer is None:
        return []
    return list(
        BrowserDomainAllowlist.objects
        .filter(customer=customer, is_active=True)
        .order_by('hostname')
        .values('hostname', 'include_subdomains', 'notes')
    )


def workflow_work_items(workflow: AutomationWorkflow, limit: int = 20):
    """Linked workload items, visible to global staff operators only."""
    return list(
        workflow.workload_items
        .select_related('client', 'assignee')
        .order_by('-created_at')[:limit]
    )


def version_uses_browser_actions(version) -> bool:
    if version is None or not isinstance(version.config, dict):
        return False
    return workflow_uses_browser_actions(version.config)


def execution_duration(execution: AutomationExecution):
    """Prefer the persisted duration; derive one for an in-flight execution."""
    if execution.started_at and execution.status == 'running':
        from django.utils import timezone

        return max(0.0, (timezone.now() - execution.started_at).total_seconds())
    return execution.duration_seconds or 0.0
