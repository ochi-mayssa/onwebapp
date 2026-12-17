"""Execution monitoring built exclusively on ``automation.AutomationExecution``.

The legacy simulated ``rpa_dashboard`` runs are never a source of truth here.
There is no new execution engine: this app only observes real rows that the
existing automation engine already produces.
"""
from __future__ import annotations

from django.db import models


class ExecutionObservation(models.Model):
    """A point-in-time observation of one canonical automation execution."""

    execution = models.OneToOneField(
        'automation.AutomationExecution', on_delete=models.CASCADE, related_name='ops_observation'
    )
    workflow_id = models.BigIntegerField()
    tenant_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    status = models.CharField(max_length=20)
    failure_code = models.CharField(max_length=64, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    execution_context = models.CharField(max_length=20, blank=True)
    observed_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-observed_at']
        indexes = [models.Index(fields=['status', 'observed_at'])]

    def __str__(self):
        return f'execution {self.execution_id} [{self.status}]'


class OutcomeRecord(models.Model):
    OUTCOME_CHOICES = [
        ('succeeded', 'Succeeded'),
        ('failed', 'Failed'),
        ('timed_out', 'Timed out'),
        ('cancelled', 'Cancelled'),
        ('unknown', 'Unknown'),
    ]

    proposal = models.ForeignKey(
        'ops_orchestrator.OperationalProposal', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='outcomes',
    )
    execution = models.ForeignKey(
        'automation.AutomationExecution', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='ops_outcomes',
    )
    outcome = models.CharField(max_length=20, choices=OUTCOME_CHOICES, default='unknown')
    metrics = models.JSONField(default=dict, blank=True)
    correlation_id = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'outcome {self.outcome} for execution {self.execution_id}'


class IncidentLink(models.Model):
    execution = models.ForeignKey(
        'automation.AutomationExecution', on_delete=models.CASCADE, related_name='ops_incident_links'
    )
    incident = models.ForeignKey(
        'operations.Incident', on_delete=models.CASCADE, related_name='ops_execution_links'
    )
    reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['execution', 'incident'], name='unique_execution_incident_link'),
        ]

    def __str__(self):
        return f'execution {self.execution_id} -> incident {self.incident_id}'
