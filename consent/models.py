"""Cookie-consent audit trail.

Design goals (GDPR / ePrivacy):
  * Store the minimum: a random consent id, the category booleans, the policy
    version and timestamps. The IP is stored only as a salted hash so it can
    be correlated for fraud/debugging but cannot be reversed to an address.
  * One row per visitor (keyed by ``consent_id``); the row is updated when the
    visitor changes their mind, so the record always reflects the *current*
    configuration together with the timestamps of the first and last change.
  * Consent expires. At that point every optional category is treated as
    withdrawn until the visitor consents again.
"""
import hashlib
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from .constants import DEFAULT_CONSENT_VERSION, OPTIONAL_CATEGORY_KEYS


def hash_ip(ip_address, salt=None):
    """Return a stable, non-reversible hash of an IP address (or ``''``)."""
    if not ip_address:
        return ''
    salt = salt or settings.SECRET_KEY
    digest = hashlib.sha256(f'{salt}:{ip_address}'.encode('utf-8')).hexdigest()
    return digest


class ConsentManager(models.Manager):
    def record(self, *, consent_id, selection, action='customize', version=None,
               user=None, ip_address='', user_agent='', expiry_days=None):
        """Create or update the consent row for ``consent_id``."""
        from datetime import timedelta

        version = version or getattr(settings, 'CONSENT_VERSION', DEFAULT_CONSENT_VERSION)
        expiry_days = (
            expiry_days if expiry_days is not None
            else getattr(settings, 'CONSENT_EXPIRY_DAYS', 180)
        )

        record = None
        if consent_id:
            record = self.filter(consent_id=consent_id).first()
        if record is None:
            record = self.model(consent_id=consent_id or uuid.uuid4())

        for key in OPTIONAL_CATEGORY_KEYS:
            setattr(record, key, bool(selection.get(key, False)))

        record.action = action
        record.policy_version = version
        record.user = user if (user and user.is_authenticated) else None
        record.ip_hash = hash_ip(ip_address)
        record.user_agent = (user_agent or '')[:255]
        record.expires_at = timezone.now() + timedelta(days=expiry_days)
        record.save()
        return record


class ConsentRecord(models.Model):
    ACTION_ACCEPT_ALL = 'accept_all'
    ACTION_REJECT_ALL = 'reject_all'
    ACTION_CUSTOMIZE = 'customize'
    ACTION_CHOICES = (
        (ACTION_ACCEPT_ALL, 'Accepted all cookies'),
        (ACTION_REJECT_ALL, 'Rejected non-essential cookies'),
        (ACTION_CUSTOMIZE, 'Customized preferences'),
    )

    consent_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    analytics = models.BooleanField(default=False)
    marketing = models.BooleanField(default=False)
    functional = models.BooleanField(default=False)
    action = models.CharField(max_length=20, choices=ACTION_CHOICES, default=ACTION_CUSTOMIZE)
    policy_version = models.CharField(max_length=32, default=DEFAULT_CONSENT_VERSION)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='consent_records',
    )
    # Salted SHA-256 of the IP address: enough to correlate, not enough to identify.
    ip_hash = models.CharField(max_length=64, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)
    first_seen_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    objects = ConsentManager()

    class Meta:
        ordering = ('-updated_at',)
        verbose_name = 'Cookie consent record'
        verbose_name_plural = 'Cookie consent records'

    def __str__(self):
        return f'Consent {self.consent_id} ({self.policy_version})'

    def is_expired(self, at=None):
        at = at or timezone.now()
        return bool(self.expires_at and self.expires_at <= at)

    def granted(self, category):
        """Whether ``category`` is currently consented to."""
        if category in ('necessary',):
            return True
        if category not in OPTIONAL_CATEGORY_KEYS:
            return False
        if self.is_expired():
            return False
        return bool(getattr(self, category, False))

    def as_dict(self):
        return {
            'consent_id': str(self.consent_id),
            'necessary': True,
            'analytics': self.granted('analytics'),
            'marketing': self.granted('marketing'),
            'functional': self.granted('functional'),
            'action': self.action,
            'version': self.policy_version,
            'expires_at': self.expires_at.isoformat() if self.expires_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }
