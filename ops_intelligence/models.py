"""Intelligence persistence: versioned prompts and invocation records.

The raw rendered prompt is never stored.  Only a SHA-256 of the rendered prompt
(plus the template name/version) is persisted, so operators can correlate an
invocation without retaining potentially sensitive content.
"""
from __future__ import annotations

import hashlib

from django.db import models

from ops_common.enums import InvocationStatus


class PromptTemplate(models.Model):
    name = models.CharField(max_length=120)
    version = models.PositiveIntegerField(default=1)
    system_prompt = models.TextField()
    user_template = models.TextField()
    output_schema = models.JSONField(default=dict)
    is_active = models.BooleanField(default=False)
    checksum = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name', '-version']
        constraints = [
            models.UniqueConstraint(fields=['name', 'version'], name='unique_prompt_name_version'),
        ]

    def __str__(self):
        return f'{self.name} v{self.version}'

    def compute_checksum(self) -> str:
        material = '\n'.join([
            self.name,
            str(self.version),
            self.system_prompt or '',
            self.user_template or '',
        ])
        return hashlib.sha256(material.encode('utf-8')).hexdigest()

    def save(self, *args, **kwargs):
        self.checksum = self.compute_checksum()
        return super().save(*args, **kwargs)


class ModelInvocation(models.Model):
    provider = models.CharField(max_length=64)
    model_name = models.CharField(max_length=120, blank=True)
    prompt_template = models.ForeignKey(
        PromptTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name='invocations'
    )
    prompt_name = models.CharField(max_length=120)
    prompt_version = models.PositiveIntegerField(default=0)
    prompt_sha256 = models.CharField(max_length=64, blank=True)
    principal = models.ForeignKey(
        'ops_governance.AIServicePrincipal', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='invocations',
    )
    correlation_id = models.CharField(max_length=64, db_index=True, blank=True)
    status = models.CharField(max_length=20, choices=InvocationStatus.choices)
    structured_output = models.JSONField(default=dict, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cost_estimate = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    error_code = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['principal', 'created_at']),
            models.Index(fields=['status', 'created_at']),
        ]

    def __str__(self):
        return f'{self.provider}/{self.prompt_name} v{self.prompt_version} [{self.status}]'
