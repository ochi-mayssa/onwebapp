"""Local Ollama provider for governed intelligence.

This provider talks only to a loopback Ollama daemon over ``/api/chat`` using
schema-constrained JSON via the ``format`` field.  It is a real provider in the
sense that it can call a model, but it remains subject to the Phase 2 kill
switch, principal/scope checks, redaction, budgets, strict output validation and
immutable audit records.

Failure handling is intentionally closed-mouthed: errors carry stable codes and
static messages only.  Response bodies, prompts and exception details are never
included in logs or audit payloads.
"""
from __future__ import annotations

import json
from decimal import Decimal
from urllib.parse import urlparse

import requests
from django.conf import settings

from ops_common.exceptions import ProviderError, ProviderNotConfigured

from .base import ProviderRequest, ProviderResult

_LOOPBACK_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})
_DEFAULT_BASE_URL = 'http://localhost:11434'
_DEFAULT_MODEL = 'llama3.2:latest'
_DEFAULT_CONNECT_TIMEOUT = 5.0
_DEFAULT_READ_TIMEOUT = 120.0


class OllamaProviderError(ProviderError):
    """Provider failure with a stable, safe-to-audit error code."""

    def __init__(self, code: str, message: str):
        self.code = str(code)[:64]
        super().__init__(message)


def _setting(name: str, default):
    return getattr(settings, name, default)


def _loopback_base_url(raw: str | None = None) -> str:
    value = str(raw or _setting('OLLAMA_BASE_URL', _DEFAULT_BASE_URL)).strip().rstrip('/')
    parsed = urlparse(value)
    if parsed.scheme not in {'http', 'https'} or parsed.hostname not in _LOOPBACK_HOSTS:
        raise ProviderNotConfigured('OLLAMA_BASE_URL must be a loopback http(s) URL')
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ProviderNotConfigured('OLLAMA_BASE_URL must not contain credentials, query or fragment')
    return value


def _timeouts() -> tuple[float, float]:
    try:
        connect = float(_setting('OLLAMA_CONNECT_TIMEOUT_SECONDS', _DEFAULT_CONNECT_TIMEOUT))
        read = float(_setting('OLLAMA_READ_TIMEOUT_SECONDS', _DEFAULT_READ_TIMEOUT))
    except (TypeError, ValueError):
        raise ProviderNotConfigured('Ollama timeouts must be positive numbers') from None
    if connect <= 0 or read <= 0:
        raise ProviderNotConfigured('Ollama timeouts must be positive numbers')
    return connect, read


def _token_count(value, fallback: str) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return max(1, len(fallback) // 4)


class OllamaProvider:
    """Call a locally installed Ollama daemon with structured JSON output."""

    name = 'ollama'

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
    ) -> None:
        self.base_url = _loopback_base_url(base_url)
        self.model = str(model or _setting('OLLAMA_MODEL', _DEFAULT_MODEL)).strip()[:120]
        if not self.model:
            raise ProviderNotConfigured('OLLAMA_MODEL must not be empty')

        default_connect, default_read = _timeouts()
        self.connect_timeout = float(connect_timeout) if connect_timeout is not None else default_connect
        self.read_timeout = float(read_timeout) if read_timeout is not None else default_read
        if self.connect_timeout <= 0 or self.read_timeout <= 0:
            raise ProviderNotConfigured('Ollama timeouts must be positive numbers')

    @property
    def timeout(self) -> tuple[float, float]:
        """Explicit ``(connect, read)`` timeouts for the HTTP call."""
        return self.connect_timeout, self.read_timeout

    def generate(self, request: ProviderRequest) -> ProviderResult:
        schema = dict(request.output_schema or {})
        if not schema:
            raise OllamaProviderError('ollama_missing_schema', 'the provider request has no output schema')

        payload = {
            'model': self.model,
            'messages': [
                {'role': 'system', 'content': request.system_prompt},
                {'role': 'user', 'content': request.user_prompt},
            ],
            # Ollama accepts a JSON Schema object here and constrains decoding.
            'format': schema,
            'stream': False,
            'options': {
                'temperature': 0,
                'num_predict': max(1, int(request.max_output_tokens or 1024)),
            },
        }

        try:
            response = requests.post(
                f'{self.base_url}/api/chat',
                json=payload,
                timeout=self.timeout,
                headers={'Content-Type': 'application/json'},
            )
            response.raise_for_status()
        except requests.exceptions.Timeout:
            raise OllamaProviderError('ollama_timeout', 'Ollama request timed out') from None
        except requests.exceptions.ConnectionError:
            raise OllamaProviderError('ollama_connection_error', 'Ollama is not reachable') from None
        except requests.exceptions.HTTPError as exc:
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
            if status == 404:
                raise OllamaProviderError(
                    'ollama_model_unavailable', 'the configured Ollama model is not installed'
                ) from None
            if status == 400:
                raise OllamaProviderError('ollama_bad_request', 'Ollama rejected the request') from None
            raise OllamaProviderError('ollama_http_error', 'Ollama returned an HTTP error') from None
        except requests.exceptions.RequestException:
            raise OllamaProviderError('ollama_request_error', 'Ollama request failed') from None

        try:
            data = response.json()
        except (ValueError, TypeError):
            raise OllamaProviderError('ollama_invalid_json', 'Ollama returned invalid JSON') from None

        if not isinstance(data, dict):
            raise OllamaProviderError('ollama_malformed_response', 'Ollama returned a non-object response')

        message = data.get('message')
        content = message.get('content') if isinstance(message, dict) else None
        if isinstance(content, str):
            try:
                structured_output = json.loads(content)
            except (ValueError, TypeError):
                raise OllamaProviderError('ollama_invalid_json', 'Ollama returned invalid structured JSON') from None
        elif isinstance(content, dict):
            structured_output = content
        else:
            raise OllamaProviderError('ollama_malformed_response', 'Ollama returned no structured message')

        if not isinstance(structured_output, dict):
            raise OllamaProviderError('ollama_malformed_response', 'Ollama structured output is not an object')

        reported_model = data.get('model')
        model_name = self.model
        if isinstance(reported_model, str) and 0 < len(reported_model) <= 120:
            model_name = reported_model

        return ProviderResult(
            structured_output=structured_output,
            model_name=model_name,
            input_tokens=_token_count(data.get('prompt_eval_count'), request.user_prompt),
            output_tokens=_token_count(data.get('eval_count'), str(structured_output)),
            # Local inference has no external per-token charge.
            cost_estimate=Decimal('0'),
        )
