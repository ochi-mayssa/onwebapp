"""Intake bridge tests: consultations/leads -> requests -> draft workflows."""
from __future__ import annotations

from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from chatbot.models import ChatLead, ChatSession
from home.models import RPAConsultationRequest

from .access import GROUP_APPROVERS, GROUP_OPERATORS
from .execution.engine import enqueue_workflow_execution
from .execution.errors import ExecutionRejected
from .intake import (
    IntakeError,
    convert_chat_lead,
    convert_consultation,
    ensure_draft_workflow,
)
from .models import (
    AutomationExecution,
    AutomationRequest,
    AutomationWorkflow,
)
from .testing import make_user


def make_consultation(**overrides):
    data = {
        'full_name': 'Ada Lovelace',
        'business_email': 'ada@example.test',
        'company_name': 'Analytical Engines',
        'current_tools': 'Excel, SAP',
        'process_to_automate': 'Copy rows from Excel into the ERP every morning.',
        'task_frequency': 'daily',
        'time_spent': 'about 6 hours a week',
        'additional_requirements': 'Run before 8am.',
    }
    data.update(overrides)
    return RPAConsultationRequest.objects.create(**data)


def make_chat_lead(*, contact='ada@example.test', summary='Wants invoice automation.', **overrides):
    session = ChatSession.objects.create(session_id=f'session-{ChatLead.objects.count() + 1}')
    data = {
        'session': session,
        'intent': 'automation',
        'solution': 'Invoice automation',
        'summary': summary,
        'contact': contact,
        'data': {'process': 'Invoices', 'volume': '200/month'},
    }
    data.update(overrides)
    return ChatLead.objects.create(**data)


class IntakeConversionTests(TestCase):
    def test_consultation_conversion_is_idempotent_and_preserves_source(self):
        consultation = make_consultation()

        request, created = convert_consultation(consultation)

        self.assertTrue(created)
        self.assertEqual(request.status, 'submitted')
        self.assertEqual(request.source, 'consultation')
        self.assertEqual(request.source_reference, consultation.reference)
        self.assertEqual(request.customer.email, 'ada@example.test')
        self.assertIn(consultation.process_to_automate, request.description)
        self.assertIn('Excel, SAP', request.requirement_notes)
        self.assertIn('RPA consultation', request.requirement_notes)
        self.assertEqual(request.history[0]['event'], 'intake_converted')

        consultation.refresh_from_db()
        self.assertEqual(consultation.converted_request_id, request.pk)

        again, created_again = convert_consultation(consultation)
        self.assertFalse(created_again)
        self.assertEqual(again.pk, request.pk)
        self.assertEqual(AutomationRequest.objects.count(), 1)
        self.assertFalse(AutomationWorkflow.objects.exists())
        self.assertFalse(AutomationExecution.objects.exists())

    def test_chat_lead_conversion_needs_an_email_then_is_idempotent(self):
        lead = make_chat_lead(contact='call me on 555-0100', summary='No email yet.')

        with self.assertRaises(IntakeError):
            convert_chat_lead(lead)

        request, created = convert_chat_lead(lead, email='jane@example.test')

        self.assertTrue(created)
        self.assertEqual(request.source, 'chatbot')
        self.assertEqual(request.source_reference, f'chat-{lead.pk}')
        self.assertEqual(request.customer.email, 'jane@example.test')
        self.assertIn('No email yet.', request.description)
        self.assertIn('Volume: 200/month', request.requirement_notes)

        lead.refresh_from_db()
        self.assertEqual(lead.converted_request_id, request.pk)

        again, created_again = convert_chat_lead(lead, email='other@example.test')
        self.assertFalse(created_again)
        self.assertEqual(again.pk, request.pk)
        self.assertEqual(AutomationRequest.objects.count(), 1)

    def test_chat_lead_uses_email_already_in_the_contact_field(self):
        lead = make_chat_lead(contact='Reach me at jane@example.test please.')
        request, created = convert_chat_lead(lead)
        self.assertTrue(created)
        self.assertEqual(request.customer.email, 'jane@example.test')


class IntakeWorkflowTests(TestCase):
    def setUp(self):
        self.actor = make_user('intake-actor')
        self.actor.is_staff = True
        self.actor.save(update_fields=['is_staff'])
        self.consultation = make_consultation()
        self.request, _ = convert_consultation(self.consultation, actor=self.actor)

    def test_draft_workflow_is_unapproved_and_cannot_execute(self):
        workflow, created = ensure_draft_workflow(self.request, actor=self.actor)

        self.assertTrue(created)
        self.assertEqual(workflow.status, 'draft')
        self.assertFalse(workflow.managed_internally)
        version = workflow.versions.get(version_number=1)
        self.assertFalse(version.approved)
        self.assertEqual(version.config, {'steps': []})

        with self.assertRaises(ExecutionRejected) as caught:
            enqueue_workflow_execution(
                workflow,
                context=AutomationExecution.CONTEXT_INTERNAL,
                requested_by=self.actor,
                operator=self.actor,
                dispatch=False,
            )
        self.assertEqual(caught.exception.code, 'workflow_not_active')
        self.assertFalse(AutomationExecution.objects.exists())

        again, created_again = ensure_draft_workflow(self.request, actor=self.actor)
        self.assertFalse(created_again)
        self.assertEqual(again.pk, workflow.pk)
        self.assertEqual(AutomationWorkflow.objects.count(), 1)

        self.request.refresh_from_db()
        events = [entry['event'] for entry in self.request.history]
        self.assertIn('workflow_draft_created', events)


class IntakeApprovalTests(TestCase):
    def setUp(self):
        self.approver = make_user('intake-approver')
        self.approver.is_staff = True
        self.approver.save(update_fields=['is_staff'])
        group, _ = Group.objects.get_or_create(name=GROUP_APPROVERS)
        self.approver.groups.add(group)
        self.operator = make_user('intake-operator')
        operator_group, _ = Group.objects.get_or_create(name=GROUP_OPERATORS)
        self.operator.groups.add(operator_group)
        self.consultation = make_consultation()

    def test_approval_creates_a_draft_workflow_without_executing(self):
        request, _ = convert_consultation(self.consultation, actor=self.approver)
        self.client.force_login(self.approver)

        response = self.client.post(reverse('automation:approve_request', args=[request.pk]))
        self.assertEqual(response.status_code, 302)

        request.refresh_from_db()
        self.assertTrue(request.is_approved)
        self.assertEqual(request.status, 'approved')
        workflow = request.workflows.get()
        self.assertEqual(workflow.status, 'draft')
        self.assertFalse(workflow.versions.get(version_number=1).approved)
        self.assertFalse(AutomationExecution.objects.exists())
        events = [entry['event'] for entry in request.history]
        self.assertIn('request_approved', events)
        self.assertIn('workflow_draft_created', events)

    def test_conversion_view_enforces_role_and_is_idempotent(self):
        url = reverse('automation:intake_convert_consultation', args=[self.consultation.pk])

        self.client.force_login(self.operator)
        self.assertEqual(self.client.post(url).status_code, 403)

        self.client.force_login(self.approver)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertEqual(AutomationRequest.objects.count(), 1)

        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertEqual(AutomationRequest.objects.count(), 1)

        queue = self.client.get(reverse('automation:admin_queue'))
        self.assertEqual(queue.status_code, 200)
        self.assertContains(queue, self.consultation.reference)

    def test_chat_lead_conversion_view(self):
        lead = make_chat_lead(contact='555-0100')
        url = reverse('automation:intake_convert_chat_lead', args=[lead.pk])

        self.client.force_login(self.approver)
        self.assertEqual(self.client.post(url, {'email': 'lead@example.test'}).status_code, 302)

        lead.refresh_from_db()
        self.assertIsNotNone(lead.converted_request_id)
        self.assertEqual(lead.converted_request.customer.email, 'lead@example.test')
