"""Typed contracts for the internal tool registry.

A tool is an explicit, read-only adapter over first-party data.  Nothing in
this module imports Django models at module import time; adapters import what
they need lazily so the registry can be built and tested in isolation.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from ops_common.exceptions import ToolRegistrationError

#: Default hard cap on the serialized output of a tool, in bytes.
DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024

#: Every tool in this phase is read-only.  The constant exists so a future
#: phase can introduce a write policy deliberately instead of by accident.
READ_ONLY = 'read_only'


@dataclass(frozen=True)
class ToolPrincipal:
    """The identity invoking a tool.

    ``scopes`` is the resolved, server-side set of permissions.  It is never
    populated from a request body.
    """

    principal_id: int | None
    name: str
    scopes: frozenset[str] = frozenset()
    is_active: bool = False

    def has_scopes(self, required: Sequence[str]) -> bool:
        return all(scope in self.scopes for scope in required)


@dataclass(frozen=True)
class ToolContext:
    """Server-side invocation context.

    ``tenant_id`` is a ``crm.Customer`` primary key and is authoritative.  A
    tool must never trust a tenant id supplied inside ``payload``.
    """

    principal: ToolPrincipal
    tenant_id: int | None = None
    correlation_id: str = ''
    actor_user_id: int | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolSpec:
    """Immutable description of a registered tool."""

    name: str
    description: str
    version: str
    scopes: tuple[str, ...]
    input_schema: Mapping[str, Any]
    output_schema: Mapping[str, Any]
    handler: Callable[[ToolContext, Mapping[str, Any]], Mapping[str, Any]]
    requires_tenant: bool = False
    access: str = READ_ONLY
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES

    def __post_init__(self) -> None:
        if not self.name or not isinstance(self.name, str):
            raise ToolRegistrationError('tool name is required')
        if self.access != READ_ONLY:
            raise ToolRegistrationError(
                f'tool {self.name!r} is not read-only; write tools are not permitted in this phase'
            )
        if not callable(self.handler):
            raise ToolRegistrationError(f'tool {self.name!r} handler is not callable')
        if not isinstance(self.input_schema, Mapping) or not isinstance(self.output_schema, Mapping):
            raise ToolRegistrationError(f'tool {self.name!r} schemas must be mappings')
        if not isinstance(self.scopes, tuple) or not all(isinstance(s, str) for s in self.scopes):
            raise ToolRegistrationError(f'tool {self.name!r} scopes must be a tuple of strings')
        if self.max_output_bytes <= 0:
            raise ToolRegistrationError(f'tool {self.name!r} max_output_bytes must be positive')
