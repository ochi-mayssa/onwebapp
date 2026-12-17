"""Automation read-only adapter.

Reads only the canonical internal execution ledger (``AutomationExecution``
with ``execution_context='internal'``).  The legacy simulated ``rpa_dashboard``
runs are deliberately never consulted.
"""
from __future__ import annotations

from ops_common.exceptions import ToolAccessDenied

from ..contracts import ToolContext, ToolSpec

NAME = 'automation.execution_summary'
SCOPE = 'automation.read'
VERSION = '1.0.0'

INPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'days': {'type': 'integer', 'minimum': 1, 'maximum': 365},
    },
    'additionalProperties': False,
}

OUTPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'tenant_id': {'type': 'integer'},
        'window_days': {'type': 'integer'},
        'total_executions': {'type': 'integer'},
        'running_executions': {'type': 'integer'},
        'successful_executions': {'type': 'integer'},
        'failed_executions': {'type': 'integer'},
        'timed_out_executions': {'type': 'integer'},
        'pending_executions': {'type': 'integer'},
        'needs_review_executions': {'type': 'integer'},
        'success_rate': {'type': 'number'},
    },
    'required': [
        'tenant_id', 'window_days', 'total_executions', 'running_executions',
        'successful_executions', 'failed_executions', 'timed_out_executions',
        'pending_executions', 'needs_review_executions', 'success_rate',
    ],
    'additionalProperties': False,
}


def handler(context: ToolContext, payload: dict) -> dict:
    from datetime import timedelta

    from django.utils import timezone

    from automation.models import AutomationExecution
    from automation.operations import compute_dashboard_metrics, internal_execution_queryset

    tenant_id = context.tenant_id
    if not tenant_id:
        raise ToolAccessDenied('a tenant is required')

    days = int(payload.get('days', 30))
    since = timezone.now() - timedelta(days=days)
    queryset = (
        internal_execution_queryset()
        .filter(client_id=tenant_id, created_at__gte=since)
        .only('id', 'status', 'next_retry_at', 'last_heartbeat_at', 'started_at',
              'dispatch_failed', 'failure_code', 'execution_context', 'client_id')
    )
    # A tenant filter that can never match is a safe empty result, not an error.
    metrics = compute_dashboard_metrics(queryset)
    return {
        'tenant_id': tenant_id,
        'window_days': days,
        'total_executions': int(metrics['total_executions']),
        'running_executions': int(metrics['running_executions']),
        'successful_executions': int(metrics['successful_executions']),
        'failed_executions': int(metrics['failed_executions']),
        'timed_out_executions': int(metrics['timed_out_executions']),
        'pending_executions': int(metrics['pending_executions']),
        'needs_review_executions': int(metrics['needs_review_executions']),
        'success_rate': float(metrics['success_rate']),
    }


def build_spec() -> ToolSpec:
    return ToolSpec(
        name=NAME,
        description='Summarize internal automation executions for the current tenant.',
        version=VERSION,
        scopes=(SCOPE,),
        input_schema=INPUT_SCHEMA,
        output_schema=OUTPUT_SCHEMA,
        handler=handler,
        requires_tenant=True,
    )
