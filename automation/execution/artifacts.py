"""Private storage helpers for automation artifacts.

Artifacts are written outside the public ``MEDIA_URL`` tree. Only an opaque
reference is returned to the execution result; the storage key is never exposed
through results, logs, templates or API responses.
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage

from ..models import AutomationArtifact

PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
DEFAULT_MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024


def _storage() -> FileSystemStorage:
    configured = getattr(settings, 'AUTOMATION_ARTIFACT_ROOT', None)
    if configured:
        location = Path(configured)
    else:
        private_root = getattr(settings, 'PRIVATE_MEDIA_ROOT', None)
        if private_root is None:
            raise RuntimeError('PRIVATE_MEDIA_ROOT is not configured.')
        location = Path(private_root) / 'automation'
    return FileSystemStorage(location=str(location), base_url=None)


def _max_screenshot_bytes() -> int:
    try:
        return max(1024, int(getattr(
            settings,
            'AUTOMATION_BROWSER_MAX_SCREENSHOT_BYTES',
            DEFAULT_MAX_SCREENSHOT_BYTES,
        )))
    except (TypeError, ValueError):
        return DEFAULT_MAX_SCREENSHOT_BYTES


def save_screenshot(*, execution, customer, data: bytes, display_name: str = 'screenshot.png') -> AutomationArtifact:
    """Persist one PNG screenshot and its execution-owned metadata."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError('Screenshot data must be bytes.')
    payload = bytes(data)
    if not payload.startswith(PNG_SIGNATURE):
        raise ValueError('Screenshot data is not a PNG image.')
    if len(payload) > _max_screenshot_bytes():
        raise ValueError('Screenshot exceeds the configured size limit.')

    storage = _storage()
    key = f'executions/{int(execution.pk)}/screenshots/{uuid.uuid4().hex}.png'
    saved_name = storage.save(key, ContentFile(payload))
    try:
        return AutomationArtifact.objects.create(
            execution=execution,
            customer=customer,
            kind=AutomationArtifact.KIND_SCREENSHOT,
            display_name=display_name[:200],
            storage_key=saved_name,
            content_type='image/png',
            byte_size=len(payload),
            sha256=hashlib.sha256(payload).hexdigest(),
        )
    except Exception:
        storage.delete(saved_name)
        raise
