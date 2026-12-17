"""Correlation and stable identifier helpers."""
from __future__ import annotations

import uuid


def new_correlation_id(prefix: str = 'ops') -> str:
    """Return a collision-resistant correlation id suitable for audit links."""
    safe_prefix = ''.join(ch for ch in str(prefix or 'ops') if ch.isalnum() or ch in '_-')[:24]
    return f'{safe_prefix or "ops"}-{uuid.uuid4().hex}'


def short_hash(value: str) -> str:
    """Stable short hash for logs without exposing the original value."""
    import hashlib

    return hashlib.sha256(str(value or '').encode('utf-8')).hexdigest()[:16]
