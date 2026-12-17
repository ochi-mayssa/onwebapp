"""AI service-principal identity.

Principals are not Django users.  Authentication is by opaque bearer token;
only a hash and short prefix are stored.  A principal is inactive until an
operator explicitly activates it.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

from django.utils import timezone

from ops_common.enums import ActorType
from ops_common.exceptions import PrincipalAuthenticationError

from .audit import record_event
from .models import AIPrincipalScope, AIServicePrincipal, ToolScope


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode('utf-8')).hexdigest()


def issue_token() -> tuple[str, str, str]:
    """Return ``(raw_token, prefix, hash)``.  The raw token is never stored."""
    prefix = f'ops_{secrets.token_hex(4)}'
    raw_token = f'{prefix}_{secrets.token_urlsafe(32)}'
    return raw_token, prefix, _hash_token(raw_token)


def create_principal(
    name: str,
    *,
    scopes=(),
    is_active: bool = False,
    created_by=None,
    correlation_id: str = '',
) -> tuple[AIServicePrincipal, str]:
    """Create a principal and return ``(principal, raw_token)``.

    ``raw_token`` is shown once and cannot be recovered from storage.
    """
    raw_token, prefix, token_hash = issue_token()
    principal = AIServicePrincipal.objects.create(
        name=str(name)[:120],
        token_prefix=prefix,
        token_hash=token_hash,
        is_active=bool(is_active),
    )
    for code in scopes:
        grant_scope(principal, code, actor_user=created_by, correlation_id=correlation_id)
    record_event(
        event_type='principal.created',
        action='create_ai_principal',
        actor_type=ActorType.HUMAN if created_by else ActorType.SYSTEM,
        actor_user=created_by,
        principal=principal,
        object_type='AIServicePrincipal',
        object_id=principal.pk,
        payload={'name': principal.name, 'active': principal.is_active, 'scopes': list(scopes)},
        correlation_id=correlation_id,
    )
    return principal, raw_token


def authenticate(raw_token: str) -> AIServicePrincipal:
    """Resolve a bearer token to an active principal or raise."""
    token = str(raw_token or '')
    if not token.startswith('ops_'):
        raise PrincipalAuthenticationError('invalid credentials')
    digest = _hash_token(token)
    principal = AIServicePrincipal.objects.filter(token_hash=digest).first()
    if principal is None or not hmac.compare_digest(principal.token_hash, digest):
        raise PrincipalAuthenticationError('invalid credentials')
    if not principal.is_active:
        raise PrincipalAuthenticationError('principal is inactive')
    if principal.expires_at and principal.expires_at <= timezone.now():
        raise PrincipalAuthenticationError('principal has expired')
    AIServicePrincipal.objects.filter(pk=principal.pk).update(last_used_at=timezone.now())
    return principal


def set_active(principal: AIServicePrincipal, active: bool, *, actor_user=None, correlation_id: str = '') -> None:
    if actor_user is not None and not getattr(actor_user, 'is_authenticated', False):
        raise PrincipalAuthenticationError('a human actor is required')
    AIServicePrincipal.objects.filter(pk=principal.pk).update(is_active=bool(active))
    principal.is_active = bool(active)
    record_event(
        event_type='principal.status_changed',
        action='activate' if active else 'deactivate',
        actor_type=ActorType.HUMAN if actor_user else ActorType.SYSTEM,
        actor_user=actor_user,
        principal=principal,
        object_type='AIServicePrincipal',
        object_id=principal.pk,
        payload={'active': bool(active)},
        correlation_id=correlation_id,
    )


def grant_scope(principal: AIServicePrincipal, code: str, *, expires_at=None, actor_user=None, correlation_id: str = '') -> AIPrincipalScope:
    scope, _ = ToolScope.objects.get_or_create(code=str(code)[:64])
    grant, _ = AIPrincipalScope.objects.update_or_create(
        principal=principal, scope=scope, defaults={'expires_at': expires_at}
    )
    record_event(
        event_type='principal.scope_granted',
        action='grant_scope',
        actor_type=ActorType.HUMAN if actor_user else ActorType.SYSTEM,
        actor_user=actor_user,
        principal=principal,
        object_type='AIServicePrincipal',
        object_id=principal.pk,
        payload={'scope': scope.code, 'expires_at': expires_at.isoformat() if expires_at else None},
        correlation_id=correlation_id,
    )
    return grant


def revoke_scope(principal: AIServicePrincipal, code: str, *, actor_user=None, correlation_id: str = '') -> None:
    AIPrincipalScope.objects.filter(principal=principal, scope__code=str(code)).delete()
    record_event(
        event_type='principal.scope_revoked',
        action='revoke_scope',
        actor_type=ActorType.HUMAN if actor_user else ActorType.SYSTEM,
        actor_user=actor_user,
        principal=principal,
        object_type='AIServicePrincipal',
        object_id=principal.pk,
        payload={'scope': str(code)},
        correlation_id=correlation_id,
    )


def active_scope_codes(principal: AIServicePrincipal) -> set[str]:
    return principal.active_scope_codes()
