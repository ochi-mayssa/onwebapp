"""Provider factory.

Supported providers are the deterministic ``mock`` and the loopback-only
``ollama`` provider.  Any other name — including external hosted services —
raises ``ProviderNotConfigured``.  There is no fallback chain and no silent
substitution: an unavailable or misconfigured provider fails closed.
"""
from __future__ import annotations

from django.conf import settings

from ops_common.exceptions import ProviderNotConfigured

from .mock import MockProvider
from .ollama import OllamaProvider

_SUPPORTED = {
    'mock': MockProvider,
    'ollama': OllamaProvider,
}


def configured_provider_name() -> str:
    return str(getattr(settings, 'OPS_LLM_PROVIDER', 'mock') or 'mock').strip().lower()


def get_provider(name: str | None = None):
    provider_name = (name or configured_provider_name()).strip().lower()
    provider_class = _SUPPORTED.get(provider_name)
    if provider_class is None:
        raise ProviderNotConfigured(
            f'provider {provider_name!r} is not configured; supported providers: '
            + ', '.join(sorted(_SUPPORTED))
        )
    return provider_class()
