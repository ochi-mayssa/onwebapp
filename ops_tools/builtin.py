"""Built-in tool catalogue.

The catalogue is a fixed tuple of factory callables.  Registration is an
explicit call to :func:`register_builtin_tools`; importing this module never
mutates a global registry, which keeps tests deterministic.
"""
from __future__ import annotations

from .adapters import automation_ops, crm, execution_failures, monitoring
from .registry import ToolRegistry

_ADAPTERS = (crm, automation_ops, execution_failures, monitoring)


def builtin_specs():
    return tuple(adapter.build_spec() for adapter in _ADAPTERS)


def register_builtin_tools(registry: ToolRegistry) -> ToolRegistry:
    for spec in builtin_specs():
        registry.register(spec)
    return registry
