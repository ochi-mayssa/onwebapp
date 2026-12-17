from __future__ import annotations

from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from crm.models import Customer

from .security.crypto import ENVELOPE_MARKER, decrypt_json, encrypt_json
from .security.redaction import redact_mapping
from .security.ssrf import is_ip_literal, normalise_hostname


class AutomationRequest(models.Model):
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitted', 'Submitted'),
        ('reviewing', 'Reviewing'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('active', 'Active'),
        ('suspended', 'Suspended'),
        ('cancelled', 'Cancelled'),
    ]
    SOURCE_CHOICES = [
        ('manual', 'Manual request'),
        ('consultation', 'RPA consultation form'),
        ('chatbot', 'Chatbot consultation'),
    ]

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='automation_requests')
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='automation_requests')
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='manual', db_index=True)
    source_reference = models.CharField(
        max_length=64, blank=True,
        help_text='Reference of the originating consultation/lead, when any.',
    )
    title = models.CharField(max_length=200)
    description = models.TextField()
    requirement_notes = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    is_approved = models.BooleanField(default=False)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_automation_requests')
    approved_at = models.DateTimeField(null=True, blank=True)
    needs_review = models.BooleanField(default=False)
    config = models.JSONField(default=dict, blank=True)
    history = models.JSONField(
        default=list, blank=True,
        help_text='Append-only intake/review audit trail (no secret values).',
    )
    setup_cost = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    recurring_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['customer', 'status']),
            models.Index(fields=['requested_by', 'status']),
            models.Index(fields=['source', 'source_reference']),
        ]

    def __str__(self):
        return f'{self.title} ({self.status})'

    def log_event(self, event, *, actor=None, note='', **extra):
        """Append a structured audit entry without touching executable config."""
        entry = {
            'event': event,
            'at': timezone.now().isoformat(),
            'actor': getattr(actor, 'get_username', lambda: '')(),
            'note': note,
        }
        entry.update(extra)
        self.history = [*(self.history or []), entry]
        self.save(update_fields=['history', 'updated_at'])
        return entry

    def approve(self, user):
        self.is_approved = True
        self.status = 'approved'
        self.approved_by = user
        self.approved_at = timezone.now()
        self.save(update_fields=['is_approved', 'status', 'approved_by', 'approved_at', 'updated_at'])

    def reject(self, user=None):
        self.is_approved = False
        self.status = 'rejected'
        if user:
            self.approved_by = user
        self.save(update_fields=['is_approved', 'status', 'approved_by', 'updated_at'])


class AutomationWorkflow(models.Model):
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('approved', 'Approved'),
        ('testing', 'Testing'),
        ('active', 'Active'),
        ('paused', 'Paused'),
        ('suspended', 'Suspended'),
        ('cancelled', 'Cancelled'),
    ]

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='automation_workflows')
    request = models.ForeignKey(AutomationRequest, on_delete=models.SET_NULL, null=True, blank=True, related_name='workflows')
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    trigger = models.CharField(max_length=100, default='manual', help_text='Manual, webhook, schedule, or event trigger.')
    managed_internally = models.BooleanField(
        default=False,
        help_text='OnWebApp-operated RPA. Customers cannot view or trigger these workflows.',
    )
    config = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_workflows')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_workflows')
    active_from = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['customer', 'status']),
            models.Index(fields=['customer', 'managed_internally', 'status']),
            models.Index(fields=['request', 'status']),
        ]

    def __str__(self):
        return self.title

    def activate(self):
        if self.status not in {'approved', 'testing', 'paused'}:
            raise ValidationError('Only approved or paused workflows can be activated.')
        self.status = 'active'
        self.active_from = timezone.now()
        self.save(update_fields=['status', 'active_from', 'updated_at'])

    def suspend(self):
        self.status = 'suspended'
        self.save(update_fields=['status', 'updated_at'])


class WorkflowVersion(models.Model):
    workflow = models.ForeignKey(AutomationWorkflow, on_delete=models.CASCADE, related_name='versions')
    version_number = models.PositiveIntegerField(default=1)
    config = models.JSONField(default=dict, blank=True)
    change_log = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='workflow_versions')
    created_at = models.DateTimeField(auto_now_add=True)
    approved = models.BooleanField(default=False)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_versions')

    class Meta:
        ordering = ['workflow', 'version_number']
        constraints = [models.UniqueConstraint(fields=['workflow', 'version_number'], name='unique_workflow_version')]

    def __str__(self):
        return f'{self.workflow.title} v{self.version_number}'


class IntegrationConnection(models.Model):
    PROVIDER_CHOICES = [
        ('gmail', 'Gmail'),
        ('outlook', 'Outlook'),
        ('hubspot', 'HubSpot'),
        ('salesforce', 'Salesforce'),
        ('slack', 'Slack'),
        ('webhook', 'Webhook'),
        ('custom', 'Custom API'),
    ]
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('inactive', 'Inactive'),
        ('error', 'Error'),
        ('revoked', 'Revoked'),
    ]

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='integration_connections')
    name = models.CharField(max_length=200)
    provider = models.CharField(max_length=50, choices=PROVIDER_CHOICES)
    external_service = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='inactive')
    config = models.JSONField(default=dict, blank=True)
    credentials = models.JSONField(
        default=dict,
        blank=True,
        help_text='Encrypted credential envelope. Never populated with plaintext by application code.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        indexes = [models.Index(fields=['customer', 'status']), models.Index(fields=['provider', 'status'])]

    def __str__(self):
        return f'{self.name} ({self.provider})'

    def save(self, *args, **kwargs):
        # Transparently migrate legacy plaintext rows on their next save.
        if self.credentials and ENVELOPE_MARKER not in self.credentials:
            self.set_credentials(self.credentials)
        super().save(*args, **kwargs)

    def set_credentials(self, credentials: dict[str, Any]) -> None:
        """Encrypt credentials at rest using the managed automation key.

        The JSON field stores an authenticated envelope, not plaintext. Rotation is
        intentionally explicit: callers must re-save credentials after changing the
        key. Legacy plaintext rows are readable via ``get_credentials`` but are
        re-encrypted the next time they are saved through this method.
        """
        self.credentials = encrypt_json(credentials or {})

    def get_credentials(self) -> dict[str, Any]:
        """Return decrypted credentials, or raise ``CredentialDecryptionError``."""
        return decrypt_json(self.credentials)

    @property
    def redacted_config(self) -> dict[str, Any]:
        return redact_mapping(self.config or {})

    @property
    def redacted_credentials(self) -> dict[str, Any]:
        return redact_mapping(self.get_credentials())



class AutomationExecution(models.Model):
    STATUS_CHOICES = [
        ('queued', 'Queued'),
        ('running', 'Running'),
        ('succeeded', 'Succeeded'),
        ('failed', 'Failed'),
        ('timed_out', 'Timed Out'),
        ('cancelled', 'Cancelled'),
    ]
    TRIGGER_CHOICES = [
        ('manual', 'Manual'),
        ('webhook', 'Webhook'),
        ('schedule', 'Schedule'),
        ('event', 'Event'),
    ]
    CONTEXT_CUSTOMER = 'customer'
    CONTEXT_INTERNAL = 'internal'
    CONTEXT_CHOICES = [
        (CONTEXT_CUSTOMER, 'Customer automation'),
        (CONTEXT_INTERNAL, 'Internal RPA'),
    ]

    workflow = models.ForeignKey(AutomationWorkflow, on_delete=models.CASCADE, related_name='executions')
    workflow_version = models.ForeignKey(
        'WorkflowVersion',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='executions',
        help_text='The approved workflow version actually executed.',
    )
    client = models.ForeignKey(
        Customer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='automation_executions',
        help_text='Client this execution was performed for.',
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='requested_automation_executions',
        help_text='Staff user who requested this execution.',
    )
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='operated_automation_executions',
        help_text='OnWebApp operator responsible for this execution.',
    )
    work_item = models.ForeignKey(
        'workload.WorkItem',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='automation_executions',
        help_text='Optional workload item that initiated this execution.',
    )
    execution_context = models.CharField(
        max_length=20,
        choices=CONTEXT_CHOICES,
        default=CONTEXT_CUSTOMER,
        help_text='Customer automation keeps billing/quota checks; internal RPA uses the internal policy.',
    )
    subscription = models.ForeignKey('Subscription', on_delete=models.SET_NULL, null=True, blank=True, related_name='executions')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='queued')
    trigger = models.CharField(max_length=20, choices=TRIGGER_CHOICES, default='manual')
    execution_key = models.CharField(max_length=128, unique=True)
    attempt_count = models.PositiveIntegerField(default=0)
    current_step = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    duration_seconds = models.FloatField(default=0.0)
    error_message = models.TextField(blank=True)
    failure_code = models.CharField(max_length=64, blank=True, default='')
    usage_count = models.PositiveIntegerField(default=0)
    payload = models.JSONField(default=dict, blank=True)
    result = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # ---- Phase 5 reliability / audit fields -------------------------------
    # ``worker_token`` is rotated on every claim. Side effects and state writes
    # must verify it, so a superseded worker cannot overwrite a newer attempt.
    worker_token = models.CharField(max_length=64, blank=True, default='', db_index=True)
    # Heartbeat is refreshed before each step. Stale detection prefers it and
    # falls back to ``started_at`` for rows created before this field existed.
    last_heartbeat_at = models.DateTimeField(null=True, blank=True)
    # Append-only, redacted failure record. ExecutionLog is the detailed audit
    # trail; this column keeps the essential history on the execution itself.
    failure_history = models.JSONField(default=list, blank=True)
    # Operator retries are bounded separately from the engine's in-task budget.
    operator_retry_count = models.PositiveIntegerField(default=0)
    # Set when the broker publish fails after the queued row has committed, so
    # the recovery command can dispatch it instead of leaving it stranded.
    dispatch_failed = models.BooleanField(default=False)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['workflow', 'status']),
            models.Index(fields=['subscription', 'status']),
            models.Index(fields=['status', 'next_retry_at']),
            models.Index(fields=['execution_context', 'status']),
            models.Index(fields=['client', 'created_at']),
            models.Index(fields=['status', 'last_heartbeat_at']),
        ]

    def __str__(self):
        return f'{self.workflow.title} #{self.pk}'

    @property
    def is_success(self):
        return self.status == 'succeeded'

    @property
    def is_terminal(self):
        return self.status in {'succeeded', 'failed', 'timed_out', 'cancelled'}

    @property
    def is_internal(self):
        return self.execution_context == self.CONTEXT_INTERNAL



class ExecutionLog(models.Model):
    LEVEL_CHOICES = [
        ('debug', 'Debug'),
        ('info', 'Info'),
        ('warning', 'Warning'),
        ('error', 'Error'),
    ]

    execution = models.ForeignKey(AutomationExecution, on_delete=models.CASCADE, related_name='logs')
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES, default='info')
    message = models.TextField()
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']
        indexes = [models.Index(fields=['execution', 'created_at'])]

    def __str__(self):
        return f'{self.execution_id} [{self.level}]'


class ActionExecution(models.Model):
    """Durable identity and state for one logical workflow action.

    A row is keyed by ``(execution, action_index)`` so duplicate Celery
    deliveries and retries of the same logical action reuse one identity. The
    idempotency key is derived from the immutable execution key, approved
    version and action index; it is never generated from a mutable payload.

    Only sanitized metadata is stored. Request bodies, credentials, recipient
    addresses and full URLs must never be written here.
    """

    STATE_CHOICES = [
        ('pending', 'Pending'),
        ('running', 'Running'),
        ('succeeded', 'Succeeded'),
        ('failed', 'Failed'),
        ('outcome_unknown', 'Outcome unknown'),
        ('needs_review', 'Needs review'),
    ]
    FAILURE_CLASS_CHOICES = [
        ('', 'Not applicable'),
        ('pre_send', 'Failed before request was sent'),
        ('post_send_confirmed', 'Response received; provider rejected request'),
        ('post_send_unknown', 'Request may have reached provider'),
        ('provider_rejected', 'Provider rejected the request'),
        ('configuration', 'Invalid configuration'),
        ('worker_lost', 'Worker ownership lost after request'),
    ]

    execution = models.ForeignKey(
        AutomationExecution,
        on_delete=models.CASCADE,
        related_name='action_states',
    )
    workflow_version = models.ForeignKey(
        'WorkflowVersion',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='action_executions',
    )
    action_index = models.PositiveIntegerField()
    action_key = models.CharField(max_length=128)
    action_type = models.CharField(max_length=64)
    attempt = models.PositiveIntegerField(default=0)
    idempotency_key = models.CharField(max_length=128, unique=True)
    state = models.CharField(max_length=20, choices=STATE_CHOICES, default='pending', db_index=True)
    worker_token = models.CharField(max_length=64, blank=True, default='', db_index=True)
    failure_classification = models.CharField(max_length=32, choices=FAILURE_CLASS_CHOICES, blank=True, default='')
    failure_code = models.CharField(max_length=64, blank=True, default='')
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    result_metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['execution', 'action_index']
        constraints = [
            models.UniqueConstraint(
                fields=['execution', 'action_index'],
                name='unique_action_identity_per_execution',
            ),
        ]
        indexes = [
            models.Index(fields=['execution', 'state']),
            models.Index(fields=['state', 'updated_at']),
        ]

    def __str__(self):
        return f'{self.execution_id}:{self.action_index} {self.action_type} ({self.state})'

    @property
    def is_unresolved(self):
        return self.state in {'running', 'outcome_unknown', 'needs_review'}

    @property
    def is_review_required(self):
        return self.state in {'outcome_unknown', 'needs_review'}


class BrowserDomainAllowlist(models.Model):
    """Client-scoped destinations that browser automation may open.

    This is deliberately a separate, staff-managed model rather than a field in
    a workflow version. A browser action never reads domains from workflow JSON;
    it loads only active rows belonging to the execution's assigned client.
    """

    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='browser_domain_allowlist',
    )
    hostname = models.CharField(max_length=253, help_text='Exact DNS hostname, e.g. portal.example.com.')
    include_subdomains = models.BooleanField(
        default=False,
        help_text='Also allow subdomains of this hostname. IP literals are never allowed.',
    )
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_browser_allowlist_entries',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['customer', 'hostname']
        constraints = [
            models.UniqueConstraint(
                fields=['customer', 'hostname'],
                name='unique_customer_browser_domain',
            ),
        ]
        indexes = [models.Index(fields=['customer', 'is_active'])]

    def __str__(self):
        suffix = ' (+subdomains)' if self.include_subdomains else ''
        return f'{self.hostname}{suffix}'

    def clean(self):
        super().clean()
        try:
            normalised = normalise_hostname(self.hostname)
        except ValueError as exc:
            raise ValidationError({'hostname': 'Enter a valid DNS hostname.'}) from exc
        if is_ip_literal(normalised):
            raise ValidationError({'hostname': 'IP addresses cannot be allowlisted; use a DNS hostname.'})
        self.hostname = normalised

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)

    @classmethod
    def policy_for_customer(cls, customer) -> list[tuple[str, bool]]:
        if customer is None:
            return []
        return list(
            cls.objects
            .filter(customer=customer, is_active=True)
            .order_by('hostname')
            .values_list('hostname', 'include_subdomains')
        )


class AutomationArtifact(models.Model):
    """Private evidence generated by an automation execution.

    ``storage_key`` is an internal private-storage object key. It is never
    included in execution results, logs, API responses or public URLs.
    """

    KIND_SCREENSHOT = 'screenshot'
    KIND_CHOICES = [(KIND_SCREENSHOT, 'Screenshot')]

    execution = models.ForeignKey(
        AutomationExecution,
        on_delete=models.CASCADE,
        related_name='artifacts',
    )
    customer = models.ForeignKey(
        Customer,
        on_delete=models.CASCADE,
        related_name='automation_artifacts',
    )
    kind = models.CharField(max_length=30, choices=KIND_CHOICES, default=KIND_SCREENSHOT)
    display_name = models.CharField(max_length=200)
    storage_key = models.CharField(max_length=512, unique=True)
    content_type = models.CharField(max_length=100)
    byte_size = models.PositiveIntegerField(default=0)
    sha256 = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['execution', 'created_at'])]

    def __str__(self):
        return f'{self.kind}:{self.display_name} ({self.pk})'

    @property
    def public_reference(self) -> str:
        """A non-sensitive reference safe for results and staff reports."""
        return f'artifact:{self.pk}'


class Plan(models.Model):
    name = models.CharField(max_length=120)
    slug = models.SlugField(unique=True)
    description = models.TextField(blank=True)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    currency = models.CharField(max_length=8, default='USD')
    setup_fee = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal('0.00'))
    max_active_workflows = models.PositiveIntegerField(default=3)
    monthly_execution_limit = models.PositiveIntegerField(default=1000)
    features = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['price']

    def __str__(self):
        return f'{self.name} ({self.currency} {self.price})'


class Subscription(models.Model):
    STATUS_CHOICES = [
        ('trialing', 'Trialing'),
        ('active', 'Active'),
        ('past_due', 'Past Due'),
        ('cancelled', 'Cancelled'),
        ('suspended', 'Suspended'),
        ('pending_payment', 'Pending Payment'),
    ]

    customer = models.ForeignKey(Customer, on_delete=models.CASCADE, related_name='subscriptions')
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name='subscriptions')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='trialing')
    provider = models.CharField(max_length=50, default='manual', help_text='stripe, paypal, manual, etc.')
    provider_subscription_id = models.CharField(max_length=128, blank=True, default='')
    provider_customer_id = models.CharField(max_length=128, blank=True, default='')
    billing_period_start = models.DateTimeField(null=True, blank=True)
    billing_period_end = models.DateTimeField(null=True, blank=True)
    cancel_at_period_end = models.BooleanField(default=False)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    payment_status = models.CharField(max_length=30, default='pending', help_text='pending, paid, failed, refunded')
    is_active = models.BooleanField(default=False)
    started_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['provider', 'provider_subscription_id'], condition=models.Q(provider_subscription_id__gt=''), name='unique_provider_subscription_id')
        ]
        indexes = [models.Index(fields=['customer', 'status']), models.Index(fields=['provider', 'payment_status'])]

    def __str__(self):
        return f'{self.customer.name} - {self.plan.name}'

    @property
    def is_currently_active(self):
        if self.status != 'active' or not self.is_active:
            return False
        if self.billing_period_end and self.billing_period_end < timezone.now():
            return False
        return True

    def activate(self, *, period_start=None, period_end=None, payment_status='paid'):
        self.status = 'active'
        self.is_active = True
        self.payment_status = payment_status
        if period_start:
            self.billing_period_start = period_start
        if period_end:
            self.billing_period_end = period_end
        self.cancelled_at = None
        self.save(update_fields=[
            'status', 'is_active', 'payment_status', 'billing_period_start',
            'billing_period_end', 'cancelled_at', 'updated_at',
        ])

    def mark_past_due(self):
        self.status = 'past_due'
        self.is_active = False
        self.payment_status = 'failed'
        self.save(update_fields=['status', 'is_active', 'payment_status', 'updated_at'])

    def mark_cancelled(self):
        self.status = 'cancelled'
        self.is_active = False
        self.cancelled_at = self.cancelled_at or timezone.now()
        self.save(update_fields=['status', 'is_active', 'cancelled_at', 'updated_at'])


class UsageRecord(models.Model):
    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE, related_name='usage_records')
    metric = models.CharField(max_length=60, default='execution_count')
    usage_window = models.CharField(max_length=20, default='monthly')
    used_count = models.PositiveIntegerField(default=0)
    limit_value = models.PositiveIntegerField(default=0)
    recorded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-recorded_at']
        constraints = [models.UniqueConstraint(fields=['subscription', 'metric', 'usage_window'], name='unique_usage_record_window')]

    def __str__(self):
        return f'{self.subscription} {self.metric}: {self.used_count}/{self.limit_value}'


class BillingEvent(models.Model):
    PROVIDER_CHOICES = [
        ('stripe', 'Stripe'),
        ('paypal', 'PayPal'),
        ('manual', 'Manual'),
    ]

    subscription = models.ForeignKey(Subscription, on_delete=models.SET_NULL, null=True, blank=True, related_name='billing_events')
    provider = models.CharField(max_length=30, choices=PROVIDER_CHOICES, default='manual')
    event_type = models.CharField(max_length=80)
    provider_event_id = models.CharField(max_length=255, blank=True, default='')
    payload = models.JSONField(default=dict, blank=True)
    processed = models.BooleanField(default=False)
    processed_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['provider', 'provider_event_id'], condition=models.Q(provider_event_id__gt=''), name='unique_provider_event_id')]
        indexes = [models.Index(fields=['subscription', 'event_type']), models.Index(fields=['provider', 'processed'])]

    def __str__(self):
        return f'{self.event_type} ({self.provider})'
