"""Bounded, read-only evidence adapter for failed internal executions.

The model never queries Django directly. It receives this tool's redacted,
size-capped snapshot, where every returned fact carries an exact reference that
can be verified server-side after generation.

Raw payloads, result bodies, credentials, URLs and full log text are never
returned. Operational text is still treated as untrusted prompt data by the
agent layer.
"""
from __future__ import annotations

from ops_common.exceptions import ToolAccessDenied

from ..contracts import ToolContext, ToolSpec

NAME = 'automation.execution_failures'
SCOPE = 'automation.read'
VERSION = '1.0.0'
MAX_DAYS = 90
MAX_RECORDS = 20

INPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'days': {'type': 'integer', 'minimum': 1, 'maximum': MAX_DAYS},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': MAX_RECORDS},
    },
    'additionalProperties': False,
}

_ACTION_FIELDS = {
    'type': 'object',
    'properties': {
        'action_index': {'type': 'integer'},
        'action_type': {'type': 'string', 'maxLength': 80},
        'state': {'type': 'string', 'maxLength': 40},
        'failure_classification': {'type': 'string', 'maxLength': 40},
        'failure_code': {'type': 'string', 'maxLength': 64},
    },
    'required': [
        'action_index', 'action_type', 'state', 'failure_classification', 'failure_code',
    ],
    'additionalProperties': False,
}

OUTPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'tenant_id': {'type': 'integer'},
        'window_days': {'type': 'integer'},
        'execution_count': {'type': 'integer'},
        'executions': {
            'type': 'array',
            'maxItems': MAX_RECORDS,
            'items': {
                'type': 'object',
                'properties': {
                    'execution_ref': {
                        'type': 'string', 'pattern': '^execution:\\d+$', 'maxLength': 40,
                    },
                    'workflow_id': {'type': 'integer'},
                    'status': {'type': 'string', 'enum': ['failed', 'timed_out']},
                    'failure_code': {'type': 'string', 'maxLength': 64},
                    'attempt_count': {'type': 'integer'},
                    'current_step': {'type': 'integer'},
                    'duration_seconds': {'type': 'number'},
                    'dispatch_failed': {'type': 'boolean'},
                    'operator_retry_count': {'type': 'integer'},
                    'failure_reason': {'type': 'string', 'maxLength': 500},
                    'created_at': {'type': 'string', 'maxLength': 40},
                    'started_at': {'type': ['string', 'null'], 'maxLength': 40},
                    'completed_at': {'type': ['string', 'null'], 'maxLength': 40},
                    'action_signals': {
                        'type': 'array', 'maxItems': 5, 'items': _ACTION_FIELDS,
                    },
                    'evidence_refs': {
                        'type': 'array',
                        'maxItems': 12,
                        'uniqueItems': True,
                        'items': {'type': 'string', 'pattern': '^execution:\\d+:', 'maxLength': 120},
                    },
                },
                'required': [
                    'execution_ref', 'workflow_id', 'status', 'failure_code', 'attempt_count',
                    'current_step', 'duration_seconds', 'dispatch_failed', 'operator_retry_count',
                    'failure_reason', 'created_at', 'started_at', 'completed_at',
                    'action_signals', 'evidence_refs',
                ],
                'additionalProperties': False,
            },
        },
        'evidence_refs': {
            'type': 'array',
            'maxItems': 240,
            'uniqueItems': True,
            'items': {'type': 'string', 'pattern': '^execution:\\d+:', 'maxLength': 120},
        },
    },
    'required': ['tenant_id', 'window_days', 'execution_count', 'executions', 'evidence_refs'],
    'additionalProperties': False,
}


def _iso(value) -> str | None:
    return value.isoformat() if value is not None else None


def _bounded(value, default: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(1, min(parsed, maximum))


def handler(context: ToolContext, payload: dict) -> dict:
    from datetime import timedelta

    from django.utils import timezone

    from automation.operations import action_state_history, internal_execution_queryset, safe_failure_reason
    from ops_monitor.interfaces import ExecutionSnapshot
    from ops_monitor.services import assert_canonical_execution

    tenant_id = context.tenant_id
    if not tenant_id:
        raise ToolAccessDenied('a tenant is required')

    days = _bounded(payload.get('days', 30), 30, MAX_DAYS)
    limit = _bounded(payload.get('limit', 10), 10, MAX_RECORDS)
    since = timezone.now() - timedelta(days=days)

    rows = (
        internal_execution_queryset()
        .filter(
            client_id=tenant_id,
            status__in=['failed', 'timed_out'],
            created_at__gte=since,
        )
        .order_by('-created_at')[:limit]
    )

    executions: list[dict] = []
    all_evidence: set[str] = set()

    for execution in rows:
        # Defence in depth: never accept a legacy or non-canonical row.
        assert_canonical_execution(execution)
        snapshot = ExecutionSnapshot.from_execution(execution)
        execution_ref = f'execution:{snapshot.execution_id}'

        evidence = [
            f'{execution_ref}:status',
            f'{execution_ref}:failure_code',
            f'{execution_ref}:failure_reason',
            f'{execution_ref}:attempt_count',
        ]

        action_signals = []
        for action in action_state_history(execution)[:5]:
            action_index = int(action.get('action_index') or 0)
            action_signals.append({
                'action_index': action_index,
                'action_type': str(action.get('action_type') or '')[:80],
                'state': str(action.get('state') or '')[:40],
                'failure_classification': str(action.get('failure_classification') or '')[:40],
                'failure_code': str(action.get('failure_code') or '')[:64],
            })
            evidence.extend([
                f'{execution_ref}:action:{action_index}:state',
                f'{execution_ref}:action:{action_index}:failure_code',
            ])

        evidence = list(dict.fromkeys(evidence))[:12]
        all_evidence.update(evidence)

        executions.append({
            'execution_ref': execution_ref,
            'workflow_id': int(snapshot.workflow_id),
            'status': snapshot.status,
            'failure_code': str(snapshot.failure_code or '')[:64],
            'attempt_count': int(snapshot.attempt_count),
            'current_step': int(getattr(execution, 'current_step', 0) or 0),
            'duration_seconds': float(getattr(execution, 'duration_seconds', 0) or 0),
            'dispatch_failed': bool(getattr(execution, 'dispatch_failed', False)),
            'operator_retry_count': int(getattr(execution, 'operator_retry_count', 0) or 0),
            # redacted at write time by automation and redacted again here.
            'failure_reason': str(safe_failure_reason(execution))[:500],
            'created_at': _iso(getattr(execution, 'created_at', None)) or '',
            'started_at': _iso(getattr(execution, 'started_at', None)),
            'completed_at': _iso(getattr(execution, 'completed_at', None)),
            'action_signals': action_signals,
            'evidence_refs': evidence,
        })

    return {
        'tenant_id': int(tenant_id),
        'window_days': days,
        'execution_count': len(executions),
        'executions': executions,
        'evidence_refs': sorted(all_evidence),
    }


def build_spec() -> ToolSpec:
    return ToolSpec(
        name=NAME,
        description='Read a bounded, redacted snapshot of failed internal automation executions.',
        version=VERSION,
        scopes=(SCOPE,),
        input_schema=INPUT_SCHEMA,
        output_schema=OUTPUT_SCHEMA,
        handler=handler,
        requires_tenant=True,
        max_output_bytes=48 * 1024,
    )
