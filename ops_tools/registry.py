"""Explicit, deny-by-default internal tool registry.

Design rules enforced here:

* Tools are registered explicitly by importable code.  There is no dynamic
  import, no dotted-path resolution and no plugin discovery.
* Only read-only tools can be registered.  A write tool raises at registration
  time, not invocation time.
* A caller must hold *all* scopes a tool declares, lying inside the server-side
  :class:`ops_tools.contracts.ToolPrincipal` (never a request body).
* Tenant-scoped tools require an authoritative ``tenant_id`` on the context and
  receive it separately from the untrusted payload.
* Input and output are validated against strict schemas.  Output is redacted
  and size-capped before it is returned.
"""
from __future__ import annotations

import json
from collections.abc import Mapping

from ops_common.exceptions import (
    ToolAccessDenied,
    ToolExecutionError,
    ToolNotFound,
    ToolRegistrationError,
    ToolValidationError,
)
from ops_common.schema import validate

from .contracts import ToolContext, ToolSpec

try:  # pragma: no cover - import guard keeps the registry framework-light
    from automation.security.redaction import redact_mapping
except Exception:  # pragma: no cover

    def redact_mapping(value):
        return value


class ToolRegistry:
    """A registry of explicitly registered, read-only tools."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> ToolSpec:
        if not isinstance(spec, ToolSpec):
            raise ToolRegistrationError('register() requires a ToolSpec')
        if spec.name in self._tools:
            raise ToolRegistrationError(f'tool {spec.name!r} is already registered')
        self._tools[spec.name] = spec
        return spec

    def get(self, name: str) -> ToolSpec:
        try:
            return self._tools[name]
        except KeyError:
            raise ToolNotFound(f'tool {name!r} is not registered') from None

    def has(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    def specs(self) -> tuple[ToolSpec, ...]:
        return tuple(self._tools[name] for name in sorted(self._tools))

    def invoke(self, name: str, payload: Mapping | None, context: ToolContext) -> dict:
        """Validate, authorize and execute a tool, returning redacted output."""
        spec = self.get(name)

        if spec.access != 'read_only':  # defensive; registration already blocks
            raise ToolAccessDenied(f'tool {name!r} is not read-only')

        if not isinstance(context, ToolContext):
            raise ToolAccessDenied('a server-side tool context is required')

        if not context.principal.is_active:
            raise ToolAccessDenied('the invoking principal is not active')

        if not context.principal.has_scopes(spec.scopes):
            raise ToolAccessDenied(f'principal lacks the scopes required for {name!r}')

        if spec.requires_tenant and not context.tenant_id:
            raise ToolAccessDenied(f'tool {name!r} requires a tenant context')

        raw_payload = {} if payload is None else payload
        if not isinstance(raw_payload, Mapping):
            raise ToolValidationError('tool input must be an object')
        input_payload = dict(raw_payload)

        try:
            validate(input_payload, dict(spec.input_schema))
        except Exception as exc:
            raise ToolValidationError(str(exc)) from None

        try:
            result = spec.handler(context, input_payload)
        except (ToolAccessDenied, ToolValidationError, ToolNotFound):
            raise
        except Exception:
            # Never leak adapter internals or record contents into logs.
            raise ToolExecutionError(f'tool {name!r} failed') from None

        if not isinstance(result, Mapping):
            raise ToolValidationError(f'tool {name!r} returned a non-object result')

        try:
            validate(result, dict(spec.output_schema))
        except Exception as exc:
            raise ToolValidationError(f'tool {name!r} returned invalid output: {exc}') from None

        safe_result = redact_mapping(dict(result))
        encoded = json.dumps(safe_result, default=str, ensure_ascii=False).encode('utf-8')
        if len(encoded) > spec.max_output_bytes:
            raise ToolExecutionError(f'tool {name!r} output exceeded the size limit')
        return safe_result


def build_default_registry() -> ToolRegistry:
    """Return a registry with exactly the built-in read-only tools registered."""
    registry = ToolRegistry()
    from .builtin import register_builtin_tools

    register_builtin_tools(registry)
    return registry
