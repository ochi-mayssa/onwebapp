"""Persistent operational proposals, approvals and execution intents.

A proposal is inert data until a separate human-controlled dispatch request
creates an immutable execution intent.  Approval never executes anything; the
controlled bridge in :mod:`ops_orchestrator.bridge` is the only path to the
existing automation engine.
"""
from __future__ import annotations

from django.conf import settings
from django.db import models

from ops_common.enums import (
    ApprovalDecision,
    ExecutionDispatchStatus,
    ProposalStatus,
    RiskClass,
)
from ops_common.exceptions import ExecutionIntentImmutable


class OperationalProposal(models.Model):
    correlation_id = models.CharField(max_length=64, db_index=True, blank=True)
    title = models.CharField(max_length=200)
    summary = models.TextField()
    intent = models.CharField(max_length=120, blank=True)
    status = models.CharField(max_length=20, choices=ProposalStatus.choices, default=ProposalStatus.DRAFT)
    risk_class = models.CharField(max_length=20, choices=RiskClass.choices, default=RiskClass.MEDIUM)
    reversible = models.BooleanField(default=False)
    confidence = models.FloatField(default=0.0)

    tenant = models.ForeignKey(
        'crm.Customer', on_delete=models.PROTECT, null=True, blank=True, related_name='ops_proposals'
    )
    requested_by_human = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='ops_proposals'
    )
    proposed_by_principal = models.ForeignKey(
        'ops_governance.AIServicePrincipal', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='proposals',
    )
    model_invocation = models.ForeignKey(
        'ops_intelligence.ModelInvocation', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='proposals',
    )

    plan = models.JSONField(default=dict, blank=True)
    plan_version = models.PositiveIntegerField(default=1)
    plan_hash = models.CharField(max_length=64, blank=True, db_index=True)
    approved_plan_hash = models.CharField(max_length=64, blank=True, db_index=True)
    approvals_required = models.PositiveIntegerField(default=1)

    submitted_at = models.DateTimeField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ops_approved_proposals',
    )
    rejected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ops_rejected_proposals',
    )
    rejection_reason = models.CharField(max_length=500, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status', 'created_at']),
            models.Index(fields=['tenant', 'status']),
        ]
        constraints = [
            models.CheckConstraint(check=models.Q(approvals_required__gte=1), name='ops_proposal_min_approvals'),
        ]

    def __str__(self):
        return f'{self.title} [{self.status}]'


class ProposalStep(models.Model):
    proposal = models.ForeignKey(OperationalProposal, on_delete=models.CASCADE, related_name='steps')
    order = models.PositiveIntegerField()
    action = models.CharField(max_length=80)
    description = models.CharField(max_length=500)

    class Meta:
        ordering = ['proposal', 'order']
        constraints = [
            models.UniqueConstraint(fields=['proposal', 'order'], name='unique_proposal_step_order'),
        ]

    def __str__(self):
        return f'{self.proposal_id}#{self.order} {self.action}'


class EvidenceReference(models.Model):
    proposal = models.ForeignKey(OperationalProposal, on_delete=models.CASCADE, related_name='evidence')
    source = models.CharField(max_length=120)
    reference = models.CharField(max_length=300)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['proposal', 'id']

    def __str__(self):
        return f'{self.source}:{self.reference}'


class ApprovalRecord(models.Model):
    """One human decision.  The approver identity is snapshotted so deletion of
    the Django user cannot erase who approved what.
    """

    proposal = models.ForeignKey(OperationalProposal, on_delete=models.CASCADE, related_name='approval_records')
    approver = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='ops_approval_records'
    )
    approver_user_id_snapshot = models.BigIntegerField()
    approver_username = models.CharField(max_length=150)
    decision = models.CharField(max_length=20, choices=ApprovalDecision.choices)
    reason = models.CharField(max_length=500, blank=True)
    plan_version = models.PositiveIntegerField(default=1)
    plan_hash = models.CharField(max_length=64, blank=True)
    evidence_refs = models.JSONField(default=list, blank=True)
    policy_decision = models.CharField(max_length=32, blank=True)
    correlation_id = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['proposal', 'created_at']
        constraints = [
            models.UniqueConstraint(
                fields=['proposal', 'approver_user_id_snapshot'], name='unique_proposal_approver'
            ),
        ]

    def __str__(self):
        return f'{self.proposal_id}:{self.approver_username}:{self.decision}'

    @property
    def is_approval(self) -> bool:
        return self.decision == ApprovalDecision.APPROVE


class ExecutionIntent(models.Model):
    """Immutable, server-built intent for one approved proposal version.

    It records what may be executed, never what the model requested.  All
    mutable dispatch state lives in :class:`ExecutionDispatch`.
    """

    proposal = models.OneToOneField(
        OperationalProposal, on_delete=models.PROTECT, related_name='execution_intent'
    )
    tenant = models.ForeignKey(
        'crm.Customer', on_delete=models.PROTECT, related_name='ops_execution_intents'
    )
    plan_version = models.PositiveIntegerField()
    plan_hash = models.CharField(max_length=64)
    execution_key = models.CharField(max_length=128, unique=True)
    action_type = models.CharField(max_length=40)
    parameters = models.JSONField(default=dict)
    workflow_id = models.PositiveIntegerField(null=True, blank=True)
    workflow_version_id = models.PositiveIntegerField(null=True, blank=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ops_execution_intents_requested',
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ops_execution_intents_approved',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['tenant', 'created_at']),
        ]

    def __str__(self):
        return f'execution-intent:{self.proposal_id}:{self.plan_hash[:12]}'

    def save(self, *args, **kwargs):
        if self.pk:
            raise ExecutionIntentImmutable('an execution intent cannot be modified')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ExecutionIntentImmutable('an execution intent cannot be deleted')


class ExecutionDispatch(models.Model):
    """Mutable result state for one immutable execution intent."""

    intent = models.OneToOneField(
        ExecutionIntent, on_delete=models.PROTECT, related_name='dispatch'
    )
    status = models.CharField(
        max_length=20, choices=ExecutionDispatchStatus.choices,
        default=ExecutionDispatchStatus.PLANNED,
    )
    automation_execution = models.ForeignKey(
        'automation.AutomationExecution', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='ops_dispatch',
    )
    attempt_count = models.PositiveIntegerField(default=0)
    error_code = models.CharField(max_length=64, blank=True)
    evidence = models.JSONField(default=dict, blank=True)
    outcome_record_id = models.PositiveIntegerField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'execution-dispatch:{self.intent_id}:{self.status}'
