"""Governance persistence: identities, scopes, policies, kill switch, audit.

Design notes
------------
* ``AIServicePrincipal`` is a standalone record.  It is intentionally *not* a
  ``django.contrib.auth`` user and cannot be granted ``is_staff``/``is_superuser``.
* ``AuditEvent`` is append-only.  ``save`` on an existing row, ``delete`` and
  bulk/queryset mutation are all rejected.  Each event is hash-chained to the
  previous one through the singleton ``AuditChainState`` row.
* Actor references on audit events are plain integer ids.  This avoids FK
  cascade/``SET_NULL`` behaviour that could rewrite or orphan audit history.
"""
from __future__ import annotations

import hashlib
import json

from django.conf import settings
from django.db import connection, models, transaction
from django.utils import timezone

from ops_common.enums import ActorType, ApprovalDecision, RiskClass
from ops_common.exceptions import AuditEventImmutable

GENESIS_HASH = '0' * 64


def _canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), default=str, ensure_ascii=False)


class ToolScope(models.Model):
    """A named permission that a tool can require and a principal can hold."""

    code = models.CharField(max_length=64, unique=True)
    description = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['code']

    def __str__(self):
        return self.code


class AIServicePrincipal(models.Model):
    """A non-human identity used for intelligence-driven operations.

    Only a hash and a short prefix of the bearer token are stored.  The raw
    token is returned exactly once at creation and never persisted.
    """

    name = models.CharField(max_length=120, unique=True)
    token_prefix = models.CharField(max_length=16, db_index=True)
    token_hash = models.CharField(max_length=64, unique=True)
    is_active = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    # Hard-coded so nothing can accidentally treat this record as a Django user.
    is_staff = False
    is_superuser = False

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    @property
    def is_authenticated(self) -> bool:  # explicit: this is not a Django user
        return False

    def has_scope(self, code: str) -> bool:
        return self.scopes.filter(scope__code=code).filter(
            models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=timezone.now())
        ).exists()

    def active_scope_codes(self) -> set[str]:
        return set(
            self.scopes.filter(
                models.Q(expires_at__isnull=True) | models.Q(expires_at__gt=timezone.now())
            ).values_list('scope__code', flat=True)
        )


class AIPrincipalScope(models.Model):
    """Grant of one :class:`ToolScope` to one principal, optionally expiring."""

    principal = models.ForeignKey(AIServicePrincipal, on_delete=models.CASCADE, related_name='scopes')
    scope = models.ForeignKey(ToolScope, on_delete=models.CASCADE, related_name='principal_grants')
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['principal', 'scope'], name='unique_principal_scope'),
        ]

    def __str__(self):
        return f'{self.principal_id}:{self.scope_id}'


class ApprovalPolicy(models.Model):
    """Per-risk-class approval requirements."""

    risk_class = models.CharField(max_length=20, choices=RiskClass.choices, unique=True)
    required_approvals = models.PositiveIntegerField(default=1)
    allowed_approver_groups = models.JSONField(
        default=list, blank=True, help_text='Group names allowed to approve; empty means default RPA approvers.'
    )
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['risk_class']

    def __str__(self):
        return f'{self.risk_class}: {self.required_approvals}'


class KillSwitch(models.Model):
    """Singleton, fail-safe switch.

    ``is_enabled=False`` (the default) means intelligence-driven operations are
    *blocked*.  Intelligence also requires ``settings.OPS_INTELLIGENCE_ENABLED``.
    """

    SINGLETON_ID = 1

    is_enabled = models.BooleanField(default=False)
    reason = models.CharField(max_length=255, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Kill switch'
        verbose_name_plural = 'Kill switch'

    def __str__(self):
        return 'enabled' if self.is_enabled else 'disabled'

    @classmethod
    def load(cls) -> 'KillSwitch':
        obj, _ = cls.objects.get_or_create(pk=cls.SINGLETON_ID)
        return obj


class AuditQuerySet(models.QuerySet):
    """QuerySet that refuses every bulk mutation path."""

    def update(self, **kwargs):  # noqa: D401 - explicit guard
        raise AuditEventImmutable('audit events are append-only')

    def delete(self):
        raise AuditEventImmutable('audit events are append-only')

    def bulk_create(self, *args, **kwargs):
        raise AuditEventImmutable('audit events must be appended one at a time')

    def bulk_update(self, *args, **kwargs):
        raise AuditEventImmutable('audit events are append-only')


class AuditManager(models.Manager.from_queryset(AuditQuerySet)):
    pass


class AuditEvent(models.Model):
    """Immutable, hash-chained audit record.

    Payloads must already be free of secrets; the service layer redacts before
    constructing an event, and the model re-hashes exactly what it stores.
    """

    sequence = models.PositiveBigIntegerField(unique=True)
    correlation_id = models.CharField(max_length=64, db_index=True, blank=True)
    event_type = models.CharField(max_length=64, db_index=True)
    actor_type = models.CharField(max_length=16, choices=ActorType.choices, default=ActorType.SYSTEM)
    actor_user_id = models.BigIntegerField(null=True, blank=True)
    principal_id = models.BigIntegerField(null=True, blank=True)
    object_type = models.CharField(max_length=64, blank=True)
    object_id = models.CharField(max_length=64, blank=True)
    action = models.CharField(max_length=120)
    decision = models.CharField(max_length=20, choices=ApprovalDecision.choices, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    payload_hash = models.CharField(max_length=64)
    previous_hash = models.CharField(max_length=64)
    event_hash = models.CharField(max_length=64, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = AuditManager()

    class Meta:
        ordering = ['sequence']
        indexes = [
            models.Index(fields=['event_type', 'created_at']),
            models.Index(fields=['object_type', 'object_id']),
        ]

    def __str__(self):
        return f'#{self.sequence} {self.event_type}'

    def _compute_event_hash(self) -> str:
        material = '|'.join([
            str(self.sequence),
            self.correlation_id or '',
            self.event_type,
            self.actor_type,
            str(self.actor_user_id or ''),
            str(self.principal_id or ''),
            self.object_type or '',
            self.object_id or '',
            self.action,
            self.decision or '',
            self.payload_hash,
            self.previous_hash,
        ])
        return hashlib.sha256(material.encode('utf-8')).hexdigest()

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise AuditEventImmutable('audit events cannot be updated')
        if kwargs.get('update_fields'):
            raise AuditEventImmutable('audit events cannot be updated')

        with transaction.atomic():
            state_qs = AuditChainState.objects.all()
            if connection.features.has_select_for_update:
                state_qs = state_qs.select_for_update()
            state, _ = state_qs.get_or_create(
                pk=AuditChainState.SINGLETON_ID,
                defaults={'last_hash': GENESIS_HASH, 'last_sequence': 0},
            )
            self.sequence = state.last_sequence + 1
            self.previous_hash = state.last_hash or GENESIS_HASH
            self.payload_hash = hashlib.sha256(_canonical_json(self.payload or {}).encode('utf-8')).hexdigest()
            self.event_hash = self._compute_event_hash()
            super().save(*args, **kwargs)
            AuditChainState.objects.filter(pk=state.pk).update(
                last_hash=self.event_hash, last_sequence=self.sequence
            )
        return None

    def delete(self, *args, **kwargs):
        raise AuditEventImmutable('audit events cannot be deleted')


class AuditChainState(models.Model):
    """Singleton head pointer for the audit hash chain."""

    SINGLETON_ID = 1

    last_hash = models.CharField(max_length=64, default=GENESIS_HASH)
    last_sequence = models.PositiveBigIntegerField(default=0)

    class Meta:
        verbose_name = 'Audit chain state'
        verbose_name_plural = 'Audit chain state'

    def __str__(self):
        return f'seq={self.last_sequence}'
