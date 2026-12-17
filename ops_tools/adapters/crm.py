"""CRM read-only adapter.  Tenant scoped by construction."""
from __future__ import annotations

from ops_common.exceptions import ToolAccessDenied

from ..contracts import ToolContext, ToolSpec

NAME = 'crm.customer_summary'
SCOPE = 'crm.read'
VERSION = '1.0.0'

INPUT_SCHEMA = {
    'type': 'object',
    'properties': {},
    'additionalProperties': False,
}

OUTPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'tenant_id': {'type': 'integer'},
        'name': {'type': 'string', 'maxLength': 255},
        'customer_type': {'type': 'string', 'maxLength': 40},
        'lifecycle_stage': {'type': 'string', 'maxLength': 40},
        'health_score': {'type': 'integer'},
        'is_active': {'type': 'boolean'},
    },
    'required': ['tenant_id', 'name', 'customer_type', 'lifecycle_stage', 'health_score', 'is_active'],
    'additionalProperties': False,
}


def handler(context: ToolContext, payload: dict) -> dict:
    from crm.models import Customer

    tenant_id = context.tenant_id
    if not tenant_id:
        raise ToolAccessDenied('a tenant is required')

    # Never accept a customer id from the payload; the context is authoritative.
    try:
        customer = Customer.objects.only(
            'id', 'name', 'customer_type', 'lifecycle_stage', 'current_health_score', 'user_id'
        ).get(pk=tenant_id)
    except Customer.DoesNotExist:
        raise ToolAccessDenied('tenant not available') from None

    return {
        'tenant_id': customer.id,
        'name': customer.name or '',
        'customer_type': customer.customer_type or '',
        'lifecycle_stage': customer.lifecycle_stage or '',
        'health_score': int(customer.current_health_score or 0),
        'is_active': bool(customer.user_id),
    }


def build_spec() -> ToolSpec:
    return ToolSpec(
        name=NAME,
        description='Summarize the current tenant customer record (no contacts or secrets).',
        version=VERSION,
        scopes=(SCOPE,),
        input_schema=INPUT_SCHEMA,
        output_schema=OUTPUT_SCHEMA,
        handler=handler,
        requires_tenant=True,
    )
