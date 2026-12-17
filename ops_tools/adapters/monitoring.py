"""Platform monitoring read-only adapter.

Only health *status* is exposed.  Exception details from the underlying health
helper are dropped so filesystem paths or connection strings cannot leak into
prompts or audit payloads.
"""
from __future__ import annotations

from ..contracts import ToolContext, ToolSpec

NAME = 'monitoring.platform_health'
SCOPE = 'platform.read'
VERSION = '1.0.0'

INPUT_SCHEMA = {
    'type': 'object',
    'properties': {},
    'additionalProperties': False,
}

_COMPONENT_SCHEMA = {
    'type': 'object',
    'properties': {
        'status': {'type': 'string', 'enum': ['ok', 'error']},
        'label': {'type': 'string', 'maxLength': 80},
    },
    'required': ['status', 'label'],
    'additionalProperties': False,
}

OUTPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'database': _COMPONENT_SCHEMA,
        'auth_system': _COMPONENT_SCHEMA,
        'user_model': _COMPONENT_SCHEMA,
        'overall': {'type': 'string', 'enum': ['ok', 'degraded']},
    },
    'required': ['database', 'auth_system', 'user_model', 'overall'],
    'additionalProperties': False,
}


def _component(value: dict | None) -> dict:
    value = value or {}
    status = value.get('status')
    return {
        'status': 'ok' if status == 'ok' else 'error',
        'label': str(value.get('label') or '')[:80],
    }


def handler(context: ToolContext, payload: dict) -> dict:
    from root_dashboard.services.queries import get_platform_health

    health = get_platform_health() or {}
    components = {
        'database': _component(health.get('database')),
        'auth_system': _component(health.get('auth_system')),
        'user_model': _component(health.get('user_model')),
    }
    overall = 'ok' if all(item['status'] == 'ok' for item in components.values()) else 'degraded'
    return {**components, 'overall': overall}


def build_spec() -> ToolSpec:
    return ToolSpec(
        name=NAME,
        description='Report platform health status without error details.',
        version=VERSION,
        scopes=(SCOPE,),
        input_schema=INPUT_SCHEMA,
        output_schema=OUTPUT_SCHEMA,
        handler=handler,
        requires_tenant=False,
    )
