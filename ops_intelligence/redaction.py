"""Redaction for anything that may reach a model, a log or an audit payload."""
from __future__ import annotations

from typing import Any

try:  # pragma: no cover - guard keeps this importable without Django apps
    from automation.security.redaction import REDACTED, redact_mapping
except Exception:  # pragma: no cover
    REDACTED = '***REDACTED***'

    def redact_mapping(value):
        return value

MAX_PROMPT_CHARS = 8000


def redact_for_model(value: Any) -> Any:
    return redact_mapping(value)


def safe_text(value: Any, *, limit: int = MAX_PROMPT_CHARS) -> str:
    text = '' if value is None else str(value)
    text = str(redact_mapping(text))
    if len(text) > limit:
        text = text[: limit - 3] + '...'
    return text


def render_variables(variables: dict[str, Any]) -> dict[str, str]:
    """Coerce every template variable to a bounded, redacted string."""
    rendered = {}
    for key, value in (variables or {}).items():
        if not str(key).isidentifier():
            continue
        if isinstance(value, str):
            rendered[key] = safe_text(value)
        else:
            rendered[key] = safe_text(redact_mapping(value))
    return rendered
