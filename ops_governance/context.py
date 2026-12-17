"""Bridge between governance identities and the tool registry."""
from __future__ import annotations

from ops_tools.contracts import ToolContext, ToolPrincipal

from .identity import active_scope_codes
from .models import AIServicePrincipal


def tool_context_for(
    principal: AIServicePrincipal,
    *,
    tenant_id: int | None = None,
    correlation_id: str = '',
    actor_user_id: int | None = None,
) -> ToolContext:
    """Build the authoritative server-side context for a tool invocation."""
    return ToolContext(
        principal=ToolPrincipal(
            principal_id=principal.pk,
            name=principal.name,
            scopes=frozenset(active_scope_codes(principal)),
            is_active=bool(principal.is_active),
        ),
        tenant_id=tenant_id,
        correlation_id=correlation_id,
        actor_user_id=actor_user_id,
    )
