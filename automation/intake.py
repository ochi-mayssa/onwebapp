"""Safe intake bridge for public and chatbot automation consultations.

Three intake paths feed OnWebApp's automation business:

* :class:`home.models.RPAConsultationRequest` - the public RPA form.
* :class:`chatbot.models.ChatLead` - a conversation the bot qualified.
* :class:`automation.models.AutomationRequest` - the canonical review record.

This module converts the first two into the third exactly once. It deliberately
does **not** create executions or approve anything: a converted request is still
"submitted", and any workflow it later spawns is a draft whose first version is
unapproved. The execution engine therefore keeps enforcing its own approval and
safety gates.
"""
from __future__ import annotations

import re

from django.db import transaction

from crm.models import Customer

from .models import AutomationRequest, AutomationWorkflow, WorkflowVersion

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", re.IGNORECASE)


class IntakeError(ValueError):
    """Raised when a source record cannot be converted safely."""


def first_email(*values) -> str:
    for value in values:
        if not value:
            continue
        match = _EMAIL_RE.search(str(value))
        if match:
            return match.group(0).lower()
    return ''


def _customer_for(email: str, name: str, *, company_name: str = '', source: str) -> Customer:
    email = email.strip().lower()
    if not email:
        raise IntakeError('A valid business email is required to create the request.')
    customer = Customer.objects.filter(email__iexact=email).first()
    if customer:
        return customer
    clean_name = (company_name or name or email).strip()[:255]
    return Customer.objects.create(
        name=clean_name,
        email=email,
        company_name=(company_name or '').strip()[:255],
        customer_type='COMPANY' if company_name else 'INDIVIDUAL',
        source=source,
    )


def _create_request(
    *,
    customer: Customer,
    requested_by,
    title: str,
    description: str,
    requirement_notes: str,
    source: str,
    source_reference: str,
    actor=None,
) -> AutomationRequest:
    request = AutomationRequest.objects.create(
        customer=customer,
        requested_by=requested_by,
        title=title[:200],
        description=description or '',
        requirement_notes=requirement_notes or '',
        status='submitted',
        source=source,
        source_reference=source_reference,
    )
    request.log_event(
        'intake_converted',
        actor=actor,
        note='Intake record converted into an automation request.',
        source=source,
        source_reference=source_reference,
    )
    return request


def convert_consultation(consultation, *, actor=None, email: str | None = None):
    """Convert an ``RPAConsultationRequest`` into an ``AutomationRequest``.

    Idempotent: an already-converted consultation returns its request unchanged.
    """
    if consultation.converted_request_id:
        return consultation.converted_request, False

    resolved_email = (email or consultation.business_email or '').strip().lower()
    if not first_email(resolved_email):
        raise IntakeError('The consultation has no valid business email.')

    notes = '\n'.join(part for part in (
        f'Source: RPA consultation {consultation.reference}',
        f'Contact: {consultation.full_name} <{resolved_email}>',
        f'Company: {consultation.company_name}' if consultation.company_name else '',
        f'Current tools: {consultation.current_tools}' if consultation.current_tools else '',
        f'Task frequency: {consultation.get_task_frequency_display()}'
        if consultation.task_frequency else '',
        f'Time spent: {consultation.time_spent}' if consultation.time_spent else '',
        f'Additional requirements: {consultation.additional_requirements}'
        if consultation.additional_requirements else '',
    ) if part)

    with transaction.atomic():
        customer = _customer_for(
            resolved_email,
            consultation.full_name,
            company_name=consultation.company_name,
            source='rpa_consultation',
        )
        request = _create_request(
            customer=customer,
            requested_by=consultation.user,
            title=f'RPA consultation {consultation.reference}: '
                  f'{consultation.company_name or consultation.full_name}',
            description=consultation.process_to_automate,
            requirement_notes=notes,
            source='consultation',
            source_reference=consultation.reference,
            actor=actor,
        )
        consultation.converted_request = request
        consultation.save(update_fields=['converted_request', 'updated_at'])
    return request, True


def convert_chat_lead(lead, *, actor=None, email: str | None = None):
    """Convert a ``ChatLead`` into an ``AutomationRequest``.

    Chat leads may hold a phone number rather than an email, so staff can supply
    one during conversion. Idempotent once converted.
    """
    if lead.converted_request_id:
        return lead.converted_request, False

    data = lead.data or {}
    resolved_email = first_email(
        email,
        lead.contact,
        data.get('contact') if isinstance(data, dict) else '',
        lead.summary,
    )
    if not resolved_email:
        raise IntakeError(
            'This chat lead has no business email. Add one in the conversion form.',
        )

    notes = [
        'Source: Chatbot consultation',
        f'Contact: {lead.contact}' if lead.contact else '',
        f'Intent: {lead.intent}' if lead.intent else '',
        f'Solution: {lead.solution}' if lead.solution else '',
    ]
    if isinstance(data, dict):
        for key, value in data.items():
            if value in (None, '', [], {}):
                continue
            label = str(key).replace('_', ' ').strip().title()
            notes.append(f'{label}: {value}')
    requirement_notes = '\n'.join(part for part in notes if part)

    title_bits = lead.solution or lead.intent or 'Website automation'
    with transaction.atomic():
        customer = _customer_for(
            resolved_email,
            lead.contact or title_bits,
            source='chatbot_consultation',
        )
        request = _create_request(
            customer=customer,
            requested_by=None,
            title=f'Chatbot consultation: {title_bits}',
            description=lead.summary or 'Chatbot consultation requested.',
            requirement_notes=requirement_notes,
            source='chatbot',
            source_reference=f'chat-{lead.pk}',
            actor=actor,
        )
        lead.converted_request = request
        lead.save(update_fields=['converted_request', 'updated_at'])
    return request, True


def ensure_draft_workflow(automation_request, *, actor=None):
    """Create a draft workflow shell for an approved request, once.

    The workflow starts as ``draft`` and its first version is unapproved, so the
    execution engine cannot run it until a manager configures and an approver
    approves a version.
    """
    existing = automation_request.workflows.first()
    if existing:
        return existing, False

    with transaction.atomic():
        workflow = AutomationWorkflow.objects.create(
            customer=automation_request.customer,
            request=automation_request,
            title=automation_request.title[:200],
            description=automation_request.description,
            status='draft',
            trigger='manual',
            managed_internally=False,
            created_by=actor,
            config={},
        )
        WorkflowVersion.objects.create(
            workflow=workflow,
            version_number=1,
            config={'steps': []},
            change_log=(
                'Draft version created from the approved automation request. '
                'Configure steps and approve the version before execution.'
            ),
            created_by=actor,
            approved=False,
        )
        automation_request.log_event(
            'workflow_draft_created',
            actor=actor,
            note=f'Draft workflow #{workflow.pk} created; version v1 is unapproved.',
            workflow_id=workflow.pk,
        )
    return workflow, True


def pending_consultations():
    from home.models import RPAConsultationRequest

    return (
        RPAConsultationRequest.objects
        .filter(converted_request__isnull=True, is_archived=False)
        .order_by('-created_at')
    )


def pending_chat_leads():
    from chatbot.models import ChatLead

    return (
        ChatLead.objects
        .filter(converted_request__isnull=True)
        .select_related('session')
        .order_by('-created_at')
    )
