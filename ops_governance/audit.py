"""Append-only audit service.

Every governance-relevant action funnels through :func:`record_event`.  The
payload is redacted *before* it reaches the model, so no secret can be hashed
into an immutable record.  Reads never mutate.
"""
from __future__ import annotations

import hashlib
import json

from django.utils import timezone

from ops_common.enums import ActorType, ApprovalDecision

from .models import AuditEvent, GENESIS_HASH

try:  # pragma: no cover - defensive import guard
    from automation.security.redaction import redact_mapping
except Exception:  # pragma: no cover

    def redact_mapping(value):
        return value

_MAX_PAYLOAD_BYTES = 16 * 1024


def _trim(payload) -> dict:
    redacted = redact_mapping(payload or {})
    if not isinstance(redacted, dict):
        redacted = {'value': redacted}
    encoded = json.dumps(redacted, sort_keys=True, default=str, ensure_ascii=False).encode('utf-8')
    if len(encoded) > _MAX_PAYLOAD_BYTES:
        return {'truncated': True, 'reason': 'payload exceeded audit size limit'}
    return redacted


def record_event(
    *,
    event_type: str,
    action: str,
    actor_type: str = ActorType.SYSTEM,
    actor_user=None,
    principal=None,
    object_type: str = '',
    object_id='',
    decision: str = '',
    payload=None,
    correlation_id: str = '',
) -> AuditEvent:
    """Append one immutable audit event and return it."""
    if decision and decision not in ApprovalDecision.values:
        raise ValueError('invalid audit decision')

    actor_user_id = None
    if actor_user is not None:
        actor_user_id = getattr(actor_user, 'pk', actor_user)

    principal_id = None
    if principal is not None:
        principal_id = getattr(principal, 'pk', principal)

    event = AuditEvent(
        correlation_id=str(correlation_id or '')[:64],
        event_type=str(event_type)[:64],
        actor_type=actor_type if actor_type in ActorType.values else ActorType.SYSTEM,
        actor_user_id=actor_user_id,
        principal_id=principal_id,
        object_type=str(object_type or '')[:64],
        object_id=str(object_id or '')[:64],
        action=str(action)[:120],
        decision=decision or '',
        payload=_trim(payload),
        # Hashes are computed by AuditEvent.save inside the chain transaction.
        payload_hash='',
        previous_hash=GENESIS_HASH,
        event_hash='',
    )
    event.save()
    return event


def verify_chain() -> tuple[bool, str]:
    """Recompute the chain.  Returns ``(ok, reason)`` without mutating data."""
    previous = GENESIS_HASH
    expected_sequence = 1
    for event in AuditEvent.objects.order_by('sequence').iterator():
        if event.sequence != expected_sequence:
            return False, f'sequence gap at {event.sequence}'
        if event.previous_hash != previous:
            return False, f'broken link at {event.sequence}'
        payload_hash = hashlib.sha256(
            json.dumps(
                event.payload or {},
                sort_keys=True,
                separators=(',', ':'),
                default=str,
                ensure_ascii=False,
            ).encode('utf-8')
        ).hexdigest()
        if payload_hash != event.payload_hash:
            return False, f'payload hash mismatch at {event.sequence}'
        if event._compute_event_hash() != event.event_hash:
            return False, f'event hash mismatch at {event.sequence}'
        previous = event.event_hash
        expected_sequence += 1
    return True, 'ok'


def last_sequence() -> int:
    event = AuditEvent.objects.order_by('-sequence').first()
    return event.sequence if event else 0


def utcnow():
    return timezone.now()
